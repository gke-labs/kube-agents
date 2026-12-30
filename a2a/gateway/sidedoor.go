package gateway

import (
	"context"
	"fmt"
	"log/slog"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// sideDoorDrainBound is how long Run waits for the other halves to stop once
// the first has: a door drains in-flight requests for injectShutdownGrace,
// and the chat half's own shutdown needs a moment beyond that. Bounded so a
// half that ignores its context cannot keep a gateway that has decided to
// exit alive.
const sideDoorDrainBound = 3 * injectShutdownGrace

// The side doors beside the real backends: one gateway, several ingresses.
//
// The mux carries every armed real backend, each on its own transport, so a
// door beside them competes with nothing. The doors are still not backends,
// decided 2026-09-17: a door consumes nothing and competes for nothing, and
// stage 2 of the eval transport needs the inject door and the Chat relay on
// one install so the two can be compared against it (the A2A owner's
// reading). The A2A door sits beside them for the same reason: an external
// agent and a chat user reach the same gateway.
//
// So this composite, rather than a second Deployment: Run delivers from every
// half into the same handleInbound, and everything the gateway sends back is
// routed by the conversation's own key. Backend-qualified keys are what make
// that safe -- a door's conversation is spelled `inject:...` or `a2a:...` and
// a real one is not, so no post can reach the wrong ingress.

// SideDoor is what a door beside the chat backends must be: an Adapter whose
// caller is a program, so it implements all three observer contracts. The
// composite forwards them by conversation prefix, and it can only forward
// what every door receives.
type SideDoor interface {
	Adapter
	TaskObserver
	InboundObserver
	ProbeSink
}

// DoorSpec names one door and the conversation-key prefix it owns.
type DoorSpec struct {
	Name   string
	Prefix string
	Door   SideDoor
}

// InjectDoorSpec and A2ADoorSpec are the two doors' specs, built here so the
// prefix each door routes on is the constant the door's own keys carry and
// not a second spelling of it in the main package.
func InjectDoorSpec(door *InjectAdapter) DoorSpec {
	return DoorSpec{Name: injectBackend, Prefix: injectKeyPrefix, Door: door}
}

func A2ADoorSpec(door *A2ADoor) DoorSpec {
	return DoorSpec{Name: a2aBackend, Prefix: a2aKeyPrefix, Door: door}
}

// sideDoorAdapter pairs a real backend (or the mux in front of several) with
// the doors. It is an Adapter like any half, so the gateway drives it without
// knowing there are several.
type sideDoorAdapter struct {
	primary Adapter // nil when the doors are the whole of the ingress
	doors   []DoorSpec
	log     *slog.Logger
}

// WithSideDoor puts the inject door beside a real backend, or hands back the
// door alone when there is no real backend to pair it with -- an eval install
// with no Discord token, Slack pair or Chat relay, which is the case that
// makes the door #1660's answer. Kept for the callers that have one door; the
// general form is WithSideDoors.
func WithSideDoor(primary Adapter, door *InjectAdapter, log *slog.Logger) Adapter {
	return WithSideDoors(primary, []DoorSpec{InjectDoorSpec(door)}, log)
}

// WithSideDoors puts every door beside the primary. With no primary and one
// door the door itself is returned, as before; with no primary and several
// doors the composite runs the doors alone and refuses a conversation none
// of them owns.
func WithSideDoors(primary Adapter, doors []DoorSpec, log *slog.Logger) Adapter {
	if primary == nil && len(doors) == 1 {
		return doors[0].Door
	}
	if log == nil {
		log = slog.Default()
	}
	return &sideDoorAdapter{primary: primary, doors: doors, log: log}
}

// Close closes the chat adapters behind the doors (closeAdapter).
func (s *sideDoorAdapter) Close() {
	closeAdapter(s.primary)
}

// doorFor reports which door a conversation belongs to, or nil. The prefix
// is the whole test, and it is why every door's keys are qualified: see
// injectConversationKey and a2aConversationKey.
func (s *sideDoorAdapter) doorFor(conversation string) SideDoor {
	for _, d := range s.doors {
		if strings.HasPrefix(conversation, d.Prefix) {
			return d.Door
		}
	}
	return nil
}

// Run delivers from every ingress until ctx is done, or until any stops on
// its own.
//
// Any one returning ends the gateway. The primary returns only when the
// console does: a chat backend that stops is restarted inside the mux, and
// the console is the gateway's way in when chat is broken, so a dead console
// is a restart. A gateway that kept running with a dead door would hang every
// caller on a listener nothing answers. Exiting lets the Deployment restart
// all of them.
func (s *sideDoorAdapter) Run(ctx context.Context, handler func(InboundMessage)) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()

	type half struct {
		name    string
		adapter Adapter
	}
	var halves []half
	if s.primary != nil {
		halves = append(halves, half{"the console", s.primary})
	}
	for _, d := range s.doors {
		halves = append(halves, half{"the " + d.Name + " door", d.Door})
	}

	errs := make(chan error, len(halves))
	for _, h := range halves {
		go func(h half) {
			err := h.adapter.Run(ctx, handler)
			// A half that stopped because it was asked to -- the parent's
			// cancel, or the cancel below after another half failed -- is
			// a clean shutdown, not an error to report.
			if err != nil && ctx.Err() == nil {
				s.log.Error(h.name+" stopped; the gateway is going with it", "err", err)
			}
			errs <- err
		}(h)
	}

	stopped := 0
	var first error
	select {
	case first = <-errs:
		stopped++
	case <-ctx.Done():
	}
	// Stop the others -- all, on a parent cancel -- and wait for them, so
	// the drain each does on its way out (a door's in-flight requests, the
	// chat backend's own shutdown) finishes before the gateway exits on it.
	// Returning on the first stop alone would cut that short: the process
	// exits with Run.
	cancel()
	drain := time.NewTimer(sideDoorDrainBound)
	defer drain.Stop()
	for stopped < len(halves) {
		select {
		case <-errs:
			stopped++
		case <-drain.C:
			s.log.Warn("a half of the gateway did not stop inside the drain bound; exiting without it",
				"bound", sideDoorDrainBound)
			return first
		}
	}
	return first
}

// Post, Edit and Roster route on the conversation's key.
func (s *sideDoorAdapter) Post(conversation, text string) (string, error) {
	if door := s.doorFor(conversation); door != nil {
		return door.Post(conversation, text)
	}
	if s.primary == nil {
		return "", fmt.Errorf("no ingress owns conversation %q", conversation)
	}
	return s.primary.Post(conversation, text)
}

// PostContinuation passes a continuation post (ContinuationPoster) to the
// ingress that owns the conversation, as Post does: as a continuation where
// that ingress records one, the inject door, and as a plain post otherwise
// (#9076).
func (s *sideDoorAdapter) PostContinuation(conversation, text string) (string, error) {
	if door := s.doorFor(conversation); door != nil {
		if cp, ok := door.(ContinuationPoster); ok {
			return cp.PostContinuation(conversation, text)
		}
		return door.Post(conversation, text)
	}
	if s.primary == nil {
		return "", fmt.Errorf("no ingress owns conversation %q", conversation)
	}
	if cp, ok := s.primary.(ContinuationPoster); ok {
		return cp.PostContinuation(conversation, text)
	}
	return s.primary.Post(conversation, text)
}

func (s *sideDoorAdapter) Edit(conversation, messageID, text string) error {
	if door := s.doorFor(conversation); door != nil {
		return door.Edit(conversation, messageID, text)
	}
	if s.primary == nil {
		return fmt.Errorf("no ingress owns conversation %q", conversation)
	}
	return s.primary.Edit(conversation, messageID, text)
}

// PostMessage and EditMessage route like Post and Edit.
func (s *sideDoorAdapter) PostMessage(conversation string, m OutMessage) (string, error) {
	if door := s.doorFor(conversation); door != nil {
		return door.PostMessage(conversation, m)
	}
	if s.primary == nil {
		return "", fmt.Errorf("no ingress owns conversation %q", conversation)
	}
	return s.primary.PostMessage(conversation, m)
}

func (s *sideDoorAdapter) EditMessage(conversation, messageID string, m OutMessage) error {
	if door := s.doorFor(conversation); door != nil {
		return door.EditMessage(conversation, messageID, m)
	}
	if s.primary == nil {
		return fmt.Errorf("no ingress owns conversation %q", conversation)
	}
	return s.primary.EditMessage(conversation, messageID, m)
}

func (s *sideDoorAdapter) Roster(conversation string) ([]string, bool, error) {
	if door := s.doorFor(conversation); door != nil {
		return door.Roster(conversation)
	}
	if s.primary == nil {
		return nil, false, fmt.Errorf("no ingress owns conversation %q", conversation)
	}
	return s.primary.Roster(conversation)
}

// React and RemoveReaction route on the conversation's key like the posts.
func (s *sideDoorAdapter) React(conversation, messageID, token string) error {
	if door := s.doorFor(conversation); door != nil {
		return door.React(conversation, messageID, token)
	}
	if s.primary == nil {
		return fmt.Errorf("no ingress owns conversation %q", conversation)
	}
	return s.primary.React(conversation, messageID, token)
}

func (s *sideDoorAdapter) RemoveReaction(conversation, messageID, token string) error {
	if door := s.doorFor(conversation); door != nil {
		return door.RemoveReaction(conversation, messageID, token)
	}
	if s.primary == nil {
		return fmt.Errorf("no ingress owns conversation %q", conversation)
	}
	return s.primary.RemoveReaction(conversation, messageID, token)
}

// MarkChanged and InboundVerified reach the primary for its own
// conversations when it implements them; a door draws no mark and acts on no
// verified message, so its conversations are told nothing.
func (s *sideDoorAdapter) MarkChanged(conversation, ask, settle string) {
	if s.doorFor(conversation) != nil {
		return
	}
	if observer, ok := s.primary.(MarkObserver); ok {
		observer.MarkChanged(conversation, ask, settle)
	}
}

// PostRefusal reaches the primary for its own conversations when it
// implements ConsoleRefusalPoster; anything else takes a plain notice.
func (s *sideDoorAdapter) PostRefusal(conversation, text, replySubject, inReplyTo string) (string, error) {
	if p, ok := s.primary.(ConsoleRefusalPoster); ok && s.doorFor(conversation) == nil {
		return p.PostRefusal(conversation, text, replySubject, inReplyTo)
	}
	return s.Post(conversation, text)
}

// PostTerminal reaches the primary for its own conversations when it
// implements TerminalPoster; a door's conversations take no frames
// (errNoTerminalFrames), and their callers read results through the
// observer calls.
func (s *sideDoorAdapter) PostTerminal(conversation string, t ConsoleTerminal) error {
	if s.doorFor(conversation) != nil {
		return errNoTerminalFrames
	}
	poster, ok := s.primary.(TerminalPoster)
	if !ok {
		return errNoTerminalFrames
	}
	return poster.PostTerminal(conversation, t)
}

// ShowsTaskStatus answers for the primary's own conversations; a door keeps
// its rolling line, which its caller reads.
func (s *sideDoorAdapter) ShowsTaskStatus(conversation string) bool {
	if s.doorFor(conversation) != nil {
		return false
	}
	shower, ok := s.primary.(StatusShower)
	return ok && shower.ShowsTaskStatus(conversation)
}

// PostPrivate goes to the primary for its own conversations (PrivatePoster);
// a door's conversation has one reader, its caller, and no private post.
func (s *sideDoorAdapter) PostPrivate(conversation, viewer, text string) error {
	if s.doorFor(conversation) != nil || s.primary == nil {
		return errNoPrivatePosts
	}
	poster, ok := s.primary.(PrivatePoster)
	if !ok {
		return errNoPrivatePosts
	}
	return poster.PostPrivate(conversation, viewer, text)
}

// PostConfirm goes to the door that owns the conversation, or to the
// primary for its own (ConfirmPoster); one that posts no summary message
// (the A2A door) answers errNoConfirmControl.
func (s *sideDoorAdapter) PostConfirm(conversation string, c ConfirmControl) (string, error) {
	var target Adapter = s.primary
	if door := s.doorFor(conversation); door != nil {
		target = door
	}
	if target == nil {
		return "", errNoConfirmControl
	}
	poster, ok := target.(ConfirmPoster)
	if !ok {
		return "", errNoConfirmControl
	}
	return poster.PostConfirm(conversation, c)
}

// AnswersOnLine answers for the primary's own conversations; a door keeps
// the terminal edit, which its caller reads.
func (s *sideDoorAdapter) AnswersOnLine(conversation string) bool {
	if s.doorFor(conversation) != nil {
		return false
	}
	answerer, ok := s.primary.(LineAnswerer)
	return ok && answerer.AnswersOnLine(conversation)
}

// AnswersWholeOnLine answers for the primary's own conversations; a door
// keeps the post and the terminal edit.
func (s *sideDoorAdapter) AnswersWholeOnLine(conversation string) bool {
	if s.doorFor(conversation) != nil {
		return false
	}
	answerer, ok := s.primary.(WholeLineAnswerer)
	return ok && answerer.AnswersWholeOnLine(conversation)
}

// PieceSize is the primary's for its own conversations (PieceSizer); a
// door's caller reads chat-sized pieces, discordChunk.
func (s *sideDoorAdapter) PieceSize(conversation string) int {
	if s.doorFor(conversation) != nil {
		return discordChunk
	}
	return pieceSizeOf(s.primary, conversation)
}

func (s *sideDoorAdapter) InboundVerified(conversation, messageID string, verified bool) {
	if s.doorFor(conversation) != nil {
		return
	}
	if observer, ok := s.primary.(VerifiedObserver); ok {
		observer.InboundVerified(conversation, messageID, verified)
	}
}

// ShortcutVerified reaches the primary as InboundVerified does
// (shortcutVerified); a door has no shortcut.
func (s *sideDoorAdapter) ShortcutVerified(conversation, messageID, shortcutID string, verified bool) {
	if s.doorFor(conversation) != nil {
		return
	}
	shortcutVerified(s.primary, InboundMessage{Conversation: conversation, MessageID: messageID, ShortcutID: shortcutID}, verified)
}

// OpenDirect goes to the chat stack, because the DM switch is a chat
// affordance: the caller that will one day use it is a classifier deciding to
// move a reply out of a room, which only a room has. Behind the mux a user id
// may name its backend as <backend>:<id>, and the mux routes it there with
// the bare id. A chat backend name the mux knows (gchat, slack, teams,
// discord, console) that is not armed is refused by name. On
// a one-backend mux any id without a known backend prefix goes whole to that
// backend; with several backends armed, a bare or unknown-prefixed id is
// refused. With no chat stack the first door answers, as the inject door
// alone did when it was the gateway's only ingress.
func (s *sideDoorAdapter) OpenDirect(userID string) (string, error) {
	if s.primary != nil {
		return s.primary.OpenDirect(userID)
	}
	return s.doors[0].Door.OpenDirect(userID)
}

// The TaskObserver calls route on the conversation's key like the posts: a
// door's own conversations reach that door, and every other conversation
// reaches the primary when it implements TaskObserver -- the Slack adapter
// does, for TaskStarted -- and nobody otherwise. The composite implements the
// interface unconditionally so that the gateway's type assertion finds it
// whatever the primary is; a chat backend that does not implement it is told
// nothing, which is what it would have been told if it were the only adapter.
func (s *sideDoorAdapter) primaryObserver() (TaskObserver, bool) {
	observer, ok := s.primary.(TaskObserver)
	return observer, ok
}

func (s *sideDoorAdapter) TaskStarted(conversation, taskID string) {
	if door := s.doorFor(conversation); door != nil {
		door.TaskStarted(conversation, taskID)
	} else if observer, ok := s.primaryObserver(); ok {
		observer.TaskStarted(conversation, taskID)
	}
}

// handOffObserverFor is the HandOffObserver that owns conversation: its door
// when it is one, else the primary backend, when either implements it.
func (s *sideDoorAdapter) handOffObserverFor(conversation string) (HandOffObserver, bool) {
	if door := s.doorFor(conversation); door != nil {
		observer, ok := door.(HandOffObserver)
		return observer, ok
	}
	observer, ok := s.primary.(HandOffObserver)
	return observer, ok
}

func (s *sideDoorAdapter) ObservesHandOffs(conversation string) bool {
	observer, ok := s.handOffObserverFor(conversation)
	return ok && observer.ObservesHandOffs(conversation)
}

func (s *sideDoorAdapter) TaskHandedOff(conversation, taskID string) {
	if observer, ok := s.handOffObserverFor(conversation); ok {
		observer.TaskHandedOff(conversation, taskID)
	}
}

func (s *sideDoorAdapter) TaskTerminal(conversation, taskID string, state lib.TaskState, source TerminalSource, reason string) {
	if door := s.doorFor(conversation); door != nil {
		door.TaskTerminal(conversation, taskID, state, source, reason)
	} else if observer, ok := s.primaryObserver(); ok {
		observer.TaskTerminal(conversation, taskID, state, source, reason)
	}
}

func (s *sideDoorAdapter) TaskAccepted(conversation, taskID string) {
	if door := s.doorFor(conversation); door != nil {
		door.TaskAccepted(conversation, taskID)
	} else if observer, ok := s.primaryObserver(); ok {
		observer.TaskAccepted(conversation, taskID)
	}
}

func (s *sideDoorAdapter) CancelPublished(conversation, taskID string) {
	if door := s.doorFor(conversation); door != nil {
		door.CancelPublished(conversation, taskID)
	} else if observer, ok := s.primaryObserver(); ok {
		observer.CancelPublished(conversation, taskID)
	}
}

// TaskDelivered routes like the TaskObserver calls: the owning door, else
// the primary when it implements DeliverableObserver.
func (s *sideDoorAdapter) TaskDelivered(conversation, taskID, result string) {
	if door := s.doorFor(conversation); door != nil {
		if observer, ok := door.(DeliverableObserver); ok {
			observer.TaskDelivered(conversation, taskID, result)
		}
	} else if observer, ok := s.primary.(DeliverableObserver); ok {
		observer.TaskDelivered(conversation, taskID, result)
	}
}

// TaskCardStop reaches the owning door, as TaskDelivered does.
func (s *sideDoorAdapter) TaskCardStop(conversation, taskID, text string, cardStop lib.Part) {
	if door := s.doorFor(conversation); door != nil {
		if observer, ok := door.(CardStopObserver); ok {
			observer.TaskCardStop(conversation, taskID, text, cardStop)
		}
	} else if observer, ok := s.primary.(CardStopObserver); ok {
		observer.TaskCardStop(conversation, taskID, text, cardStop)
	}
}

// MessageDropped and TurnFinished reach the owning door alone, for the same
// reason: a chat user reads their own conversation, and a door's caller is
// the one that would otherwise have to guess what became of its message.
func (s *sideDoorAdapter) MessageDropped(conversation, authorID string) {
	if door := s.doorFor(conversation); door != nil {
		door.MessageDropped(conversation, authorID)
	}
}

func (s *sideDoorAdapter) TurnFinished(conversation string) {
	if door := s.doorFor(conversation); door != nil {
		door.TurnFinished(conversation)
	}
}

// TurnQueued, ClaimRedelivery and ClaimReplay reach the owning door when it is a
// CapLineObserver (the inject door). A chat conversation's queued turn is
// told in its thread, and its redelivery needs nobody's leave, so the
// primary is asked nothing.
func (s *sideDoorAdapter) TurnQueued(conversation string) {
	if observer, ok := s.doorFor(conversation).(CapLineObserver); ok {
		observer.TurnQueued(conversation)
	}
}

func (s *sideDoorAdapter) ClaimRedelivery(conversation string, n int) bool {
	if observer, ok := s.doorFor(conversation).(CapLineObserver); ok {
		return observer.ClaimRedelivery(conversation, n)
	}
	return true
}

func (s *sideDoorAdapter) ClaimReplay(conversation string, n int) {
	if observer, ok := s.doorFor(conversation).(CapLineObserver); ok {
		observer.ClaimReplay(conversation, n)
	}
}

// SetProbe hands the gateway's probe to every door, which are the halves
// whose callers are programs (ProbeSink). The composite implements it
// unconditionally for the same reason it implements TaskObserver: the
// gateway's type assertion has to find it whatever the primary is.
func (s *sideDoorAdapter) SetProbe(probe ConversationProbe) {
	for _, d := range s.doors {
		d.Door.SetProbe(probe)
	}
}

// SubmissionMatched goes to the door that owns the conversation, as the
// task observers do; the primary never sets a submission key.
func (s *sideDoorAdapter) SubmissionMatched(ctx context.Context, conversation, taskID string) bool {
	if d := s.doorFor(conversation); d != nil {
		if observer, ok := d.(SubmissionObserver); ok {
			return observer.SubmissionMatched(ctx, conversation, taskID)
		}
	}
	return false
}

// SetTaskLocator hands the door task index to every door that can use it
// (TaskLocatorSink); implemented unconditionally, as SetProbe is.
func (s *sideDoorAdapter) SetTaskLocator(locate TaskLocator) {
	for _, d := range s.doors {
		if sink, ok := d.Door.(TaskLocatorSink); ok {
			sink.SetTaskLocator(locate)
		}
	}
}

// SetConversationTasks hands the record's task list to every door that can
// use it (ConversationTasksSink); implemented unconditionally, as SetProbe
// is.
func (s *sideDoorAdapter) SetConversationTasks(tasks ConversationTasks) {
	for _, d := range s.doors {
		if sink, ok := d.Door.(ConversationTasksSink); ok {
			sink.SetConversationTasks(tasks)
		}
	}
}

// SetHome hands the Home tab's admission rule and board reader to the
// primary, the half with a home view; implemented unconditionally for the
// same reason as SetProbe.
func (s *sideDoorAdapter) SetHome(admits HomeAdmits, board BoardReader) {
	if sink, ok := s.primary.(HomeSink); ok {
		sink.SetHome(admits, board)
	}
}

// SetBoardActor hands the board-health card's Retry and Drop route to the
// primary, the half that draws the card; implemented unconditionally for the
// same reason as SetProbe.
func (s *sideDoorAdapter) SetBoardActor(actor BoardActor) {
	if sink, ok := s.primary.(BoardActSink); ok {
		sink.SetBoardActor(actor)
	}
}

// SetBoardAdmits hands the rule a board tap is admitted by to the primary,
// as SetBoardActor hands the route.
func (s *sideDoorAdapter) SetBoardAdmits(admits BoardAdmits) {
	if sink, ok := s.primary.(BoardAdmitSink); ok {
		sink.SetBoardAdmits(admits)
	}
}

// SetSessionLookup hands the gateway's session lookup, and the idle TTL it
// is bounded by, to the primary, which is the half that wants them (the
// Slack adapter's session-thread rule; the door keys every conversation
// itself and has no such question). Implemented unconditionally for the same
// reason as SetProbe, and a primary that is not a SessionLookupSink is
// offered nothing, as it would be alone.
func (s *sideDoorAdapter) SetSessionLookup(lookup SessionLookup, idleTTL time.Duration) {
	if sink, ok := s.primary.(SessionLookupSink); ok {
		sink.SetSessionLookup(lookup, idleTTL)
	}
}

// SetSenderAdmission hands the gateway's admission gate to the primary, the
// chat half that posts in a sender's conversation; the door's callers are
// programs the door itself admits.
func (s *sideDoorAdapter) SetSenderAdmission(admits SenderAdmission) {
	if sink, ok := s.primary.(SenderAdmissionSink); ok {
		sink.SetSenderAdmission(admits)
	}
}

// SetFeedbackRecorder hands the answer-feedback recorder to the primary, the
// chat half that draws rating controls; a door's callers are programs.
func (s *sideDoorAdapter) SetFeedbackRecorder(r FeedbackRecorder) {
	if sink, ok := s.primary.(FeedbackSink); ok {
		sink.SetFeedbackRecorder(r)
	}
}

// PostStep reaches the primary for its own conversations when it implements
// ConsoleStepPoster; a door's conversations take no step frames
// (errNoTerminalFrames).
func (s *sideDoorAdapter) PostStep(conversation string, st ConsoleStepOut) error {
	if s.doorFor(conversation) != nil {
		return errNoTerminalFrames
	}
	poster, ok := s.primary.(ConsoleStepPoster)
	if !ok {
		return errNoTerminalFrames
	}
	return poster.PostStep(conversation, st)
}

// PostTurnEnd reaches the primary for its own conversations when it ends
// console turns (ConsoleTurnEnder); a door's conversation has nothing to end.
func (s *sideDoorAdapter) PostTurnEnd(conversation, inReplyTo, replySubject string, onOut bool) error {
	if e, ok := s.primary.(ConsoleTurnEnder); ok && s.doorFor(conversation) == nil {
		return e.PostTurnEnd(conversation, inReplyTo, replySubject, onOut)
	}
	return nil
}
