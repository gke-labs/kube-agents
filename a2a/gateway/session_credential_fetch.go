package gateway

import (
	"context"
	"errors"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A session pod's ask for its turn's credential (#7878). A qualifying turn
// whose pod was started after its submission carried the due marker
// (TaskRef.SessionCredentialDue) instead of a credential, since there was no
// pod UID to bind. Once the pod runs, its worker asks on
// lib.SessionTurnCredentialAskSubject(pod), and the gateway mints the turn's
// credential with the code that mints every other turn's
// (sessionTurnCredentialFor), against the pod that asked.
//
// The transport is this file's alone: startSessionCredentialAsks subscribes
// and answers, handleSessionCredentialAsk decides. Another way to carry the
// ask or the answer changes the first and not the second.

// sessionCredentialAskRetry paces the subscription's retries, as
// triggerIngressRetry paces the trigger ingress's: a gateway rolled before the
// bus has loaded its grant subscribes again once it has.
const sessionCredentialAskRetry = 10 * time.Second

// sessionCredentialAskTimeout bounds one ask's handling: the record read, the
// pod UID read, the mint and the record write.
const sessionCredentialAskTimeout = 10 * time.Second

// sessionCredentialAsksInFlight caps the asks the gateway handles at once,
// across every pod. An ask past it, or a second ask from a pod whose first is
// still being handled, is dropped unanswered: the worker asks again within
// its window, and a pod flooding its own subject costs one slot, not a
// goroutine per message.
const sessionCredentialAsksInFlight = 32

// askNoClusterView and askClusterViewNotAllowed refuse credential asks for
// session pods or requesters without the cluster view.
const (
	askNoClusterView         = "the session pod does not have the cluster view"
	askClusterViewNotAllowed = "the requester is not allowed the cluster view"
)

// sessionCredentialAsks is the in-flight bound: one slot per ask being
// handled, and the pods that hold one.
type sessionCredentialAsks struct {
	mu    sync.Mutex
	slots chan struct{}
	pods  map[string]bool
}

func newSessionCredentialAsks(n int) *sessionCredentialAsks {
	return &sessionCredentialAsks{slots: make(chan struct{}, n), pods: map[string]bool{}}
}

// take reserves a slot for pod's ask, or reports false when the gateway is at
// its bound or pod already has an ask in hand.
func (s *sessionCredentialAsks) take(pod string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.pods[pod] {
		return false
	}
	select {
	case s.slots <- struct{}{}:
	default:
		return false
	}
	s.pods[pod] = true
	return true
}

func (s *sessionCredentialAsks) release(pod string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.pods, pod)
	<-s.slots
}

var errSessionCredentialAskRefused = errors.New("the server refused the session credential ask subscription (permissions violation)")

// startSessionCredentialAsks subscribes to every session pod's ask on the
// elected gateway, and answers each only on the asking pod's own reply
// namespace: an ask naming any other reply subject is dropped unanswered.
func (g *Gateway) startSessionCredentialAsks(ctx context.Context) {
	inFlight := newSessionCredentialAsks(sessionCredentialAsksInFlight)
	denied := make(chan struct{}, 1)
	remove := g.client.OnAsyncError(func(err error) {
		if isSessionCredentialAskRefusal(err) {
			select {
			case denied <- struct{}{}:
			default:
			}
		}
	})
	go func() {
		defer remove()
		for {
			select {
			case <-denied:
			default:
			}
			sub, err := g.client.SubscribeCore(lib.SessionTurnCredentialAskWildcard, func(m *nats.Msg) {
				pod, err := lib.ParseSessionTurnCredentialAskSubject(m.Subject)
				if err != nil || !lib.ValidSessionTurnCredentialReplySubject(pod, m.Reply) {
					g.log.Info("session credential ask dropped: no reply subject in the pod's own namespace", "subject", m.Subject)
					return
				}
				// Each ask on its own goroutine: one pod's slow UID read or
				// record write holds its own session's lock, not every other
				// pod's ask behind it.
				if !inFlight.take(pod) {
					g.log.Info("session credential ask dropped: the pod's last ask is still in hand, or the gateway is at its bound", "pod", pod)
					return
				}
				go func(m *nats.Msg) {
					defer inFlight.release(pod)
					ans := g.handleSessionCredentialAsk(ctx, pod, m.Data)
					if ans == (lib.SessionTurnCredentialAnswer{}) {
						return // no answer to give: another gateway term holds the record
					}
					data, err := lib.MarshalSessionTurnCredentialAnswer(ans)
					if err != nil {
						g.log.Warn("session credential answer not encodable", "pod", pod, "err", err)
						return
					}
					if err := m.Respond(data); err != nil {
						g.log.Warn("session credential answer failed", "pod", pod, "err", err)
					}
				}(m)
			})
			if err == nil {
				select {
				case <-ctx.Done():
					sub.Stop()
					return
				case <-denied:
					sub.Stop()
					err = errSessionCredentialAskRefused
				}
			}
			g.log.Warn("session credential ask subscription failed; retrying", "err", err, "in", sessionCredentialAskRetry)
			select {
			case <-ctx.Done():
				return
			case <-time.After(sessionCredentialAskRetry):
			}
		}
	}()
}

// isSessionCredentialAskRefusal reports whether err is the server refusing
// the ask subscription; nats.go hands it with a nil subscription, so the
// subject comes from the error text.
func isSessionCredentialAskRefusal(err error) bool {
	if err == nil {
		return false
	}
	text := err.Error()
	return (errors.Is(err, nats.ErrPermissionViolation) || strings.Contains(text, "Permissions Violation")) &&
		strings.Contains(text, "Subscription to \""+lib.SessionTurnCredentialAskWildcard+"\"")
}

func refusedAsk(reason string) lib.SessionTurnCredentialAnswer {
	return lib.SessionTurnCredentialAnswer{Refused: reason}
}

// refusedAskForNow is a refusal that leaves the turn due: the worker asks
// again within its window. A pod the API does not show running yet is the
// usual one; its kubelet's status write can trail the worker's first ask.
func refusedAskForNow(reason string) lib.SessionTurnCredentialAnswer {
	return lib.SessionTurnCredentialAnswer{Refused: reason, Retry: true}
}

// askNotThisPods is the one refusal for a task no conversation holds, a
// conversation the pod does not run, and a task its conversation does not
// hold: a pod learns nothing about another conversation from which it was.
const askNotThisPods = "the turn is not this pod's"

// askReadFailed is the one refusal for a task index or conversation read that
// failed: the worker asks again, and which read failed says nothing about
// whether another conversation holds the task.
const askReadFailed = "the turn could not be read"

// handleSessionCredentialAsk answers pod's ask: the credential of the turn it
// names, minted against pod, or a refusal, which the worker treats as no
// credential. It mints only when every one of these holds:
//   - the mint is armed as at submission (MintRunClaims, SessionClusterView,
//     the seed mounted): an install that turned it off since answers none;
//   - the task is one a conversation holds, and that conversation's pod is
//     the pod that asked (sessionTurnCredentialPod), so a pod gets only its
//     own turn's credential, whatever task id it names;
//   - the turn carried the due marker and has no credential yet: each turn
//     is minted once, and never one its submission did not qualify;
//   - the turn has not ended: it is the conversation's active task, not
//     detached by a stop, and neither terminal nor canceled.
//
// The credential is recorded on the turn (TaskRef.SessionCredential) before
// it is answered, so the turn's end revokes it (publishSessionTurnEnd); a
// record that can't be written is a refusal, never an unrevocable credential.
func (g *Gateway) handleSessionCredentialAsk(ctx context.Context, pod string, data []byte) lib.SessionTurnCredentialAnswer {
	ask, err := lib.ParseSessionTurnCredentialAsk(data)
	if err != nil {
		return refusedAsk("the ask is not well formed")
	}
	if !g.cfg.MintRunClaims || !g.cfg.SessionClusterView || g.cfg.SessionSigningSeedFile == "" {
		return refusedAsk("this gateway mints no session turn credentials")
	}
	ctx, cancel := context.WithTimeout(ctx, sessionCredentialAskTimeout)
	defer cancel()
	key, err := g.lookupTaskSession(ctx, ask.Task)
	if err != nil {
		// A task index that can't be read says nothing about whose the
		// task is, so the worker asks again.
		return refusedAskForNow(askReadFailed)
	}
	if key == "" {
		return refusedAsk(askNotThisPods)
	}
	// The pod is checked once before the session lock, on a plain read, so a
	// pod naming another conversation's task doesn't take that
	// conversation's lock when the read succeeds. It refuses only a record
	// that already names another pod: a cold conversation's record reaches
	// the store before its pod's name does (the spawn writes it under the
	// lock), and a pod that asks in between is this conversation's. The
	// check under the lock decides.
	if pre, err := g.reg.Get(ctx, key); err == nil && pre != nil && pre.PodName != "" && sessionTurnCredentialPod(pre, pod) != pod {
		return refusedAsk(askNotThisPods)
	}
	l := g.lockSession(key)
	l.Lock()
	defer l.Unlock()

	var rec *SessionRecord
	if err := withRetry(ctx, kvRetryAttempts, func() error {
		var e error
		rec, e = g.reg.Get(ctx, key)
		return e
	}); err != nil {
		g.log.Warn("session credential ask refused: the conversation could not be read", lib.LogKeyTask, ask.Task, "err", err)
		return refusedAskForNow(askReadFailed)
	}
	if rec == nil {
		// Indexed, but the conversation is gone: its turn has ended, and
		// the answer is the one a task no conversation holds gets.
		return refusedAsk(askNotThisPods)
	}
	if rec.PodName == "" {
		// The spawn's write of the pod's name did not land (it is only
		// logged when it fails), or the record was rewritten without it:
		// a later write may carry it, so the worker asks again.
		return refusedAskForNow(askReadFailed)
	}
	if sessionTurnCredentialPod(rec, pod) != pod {
		g.log.Warn("session credential ask refused: the pod does not run the task's conversation", lib.LogKeyTask, ask.Task, correlationAttr(rec.correlationFor(ask.Task)), "pod", pod)
		return refusedAsk(askNotThisPods)
	}
	i := -1
	for j := range rec.Tasks {
		if rec.Tasks[j].ID == ask.Task {
			i = j
			break
		}
	}
	switch {
	case i < 0:
		return refusedAsk(askNotThisPods)
	case rec.ActiveTask == nil || rec.ActiveTask.TaskID != ask.Task || rec.ActiveTask.Detached ||
		rec.Tasks[i].TerminalObserved || rec.Tasks[i].Canceled:
		// The worker asks before its turn runs, so a turn it may ask for is
		// the conversation's active task: anything else has ended, or is
		// not running here. Read under the lock the relay ends a turn under,
		// not from the task index, which can resolve before the end. A
		// stopped turn can be detached without its Canceled mark (stoptree),
		// so Detached counts as ended too, as the recovery paths read it.
		return refusedAsk("the turn has ended")
	case rec.Tasks[i].SessionCredential != nil:
		return refusedAsk("the turn's credential was already minted")
	case !rec.Tasks[i].SessionCredentialDue:
		return refusedAsk("the turn is not due a credential")
	case rec.Tasks[i].Requester == nil:
		return refusedAsk("the turn has no requester")
	case !g.recordPodHasClusterView(rec):
		return refusedAsk(askNoClusterView)
	}
	sessionAuthors, sessionUnknown, _ := rec.sessionAuthorsOf()
	askAuthors := slices.Clone(sessionAuthors)
	if !slices.Contains(askAuthors, *rec.Tasks[i].Requester) {
		askAuthors = append(askAuthors, *rec.Tasks[i].Requester)
	}
	if !g.clusterViewAllowed(askAuthors, sessionUnknown) {
		return refusedAsk(askClusterViewNotAllowed)
	}
	// The expiry runs from the turn's own start, as it would have from its
	// submission, so a slow pod start does not lengthen the credential past
	// the turn's deadline.
	start := rec.Tasks[i].StartedAt
	if start.IsZero() || start.After(time.Now()) {
		start = time.Now()
	}
	part, cred, ok, retry := g.sessionTurnCredentialFor(ctx, rec, *rec.Tasks[i].Requester, ask.Task, rec.Tasks[i].CorrelationID, pod, time.Now(), start)
	switch {
	case !ok && retry:
		// The pod is not Running in the API yet, or the read of it failed
		// in a way that passes: the turn stays due, and the next ask may
		// find it running.
		return refusedAskForNow("the session pod could not be read as running yet")
	case !ok:
		return refusedAsk("the credential could not be minted")
	}
	c, found, err := lib.SessionTurnCredentialOf([]lib.Part{part})
	if err != nil || !found {
		return refusedAsk("the credential could not be minted")
	}
	rec.Tasks[i].SessionCredential = &cred
	rec.Tasks[i].SessionCredentialDue = false
	if err := withRetry(ctx, kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
		g.log.Warn("session credential ask refused: the turn's credential could not be recorded, so its end could not revoke it", lib.LogKeyTask, ask.Task, correlationAttr(rec.Tasks[i].CorrelationID), "err", err)
		if errors.Is(err, ErrFenced) {
			// A newer gateway term holds the record: it answers, and a
			// refusal from here could reach the pod first.
			return lib.SessionTurnCredentialAnswer{}
		}
		return refusedAskForNow("the credential could not be recorded")
	}
	g.log.Info("session turn credential minted on the pod's ask", lib.LogKeyTask, ask.Task, correlationAttr(rec.Tasks[i].CorrelationID), "pod", pod, "expires", cred.Expires)
	return lib.SessionTurnCredentialAnswer{Token: c.Token}
}
