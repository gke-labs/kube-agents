package workeradapter

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nuid"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A turn whose submission carries the due marker (lib.SessionTurnCredentialDue)
// was a turn the gateway would have minted a credential for, but its pod did
// not run yet (#7878). The worker asks for it once the pod runs, before the
// turn does, and waits a bounded time: an answer is written as a credential
// part would have been; no answer, a refusal or an error leaves the turn
// running without one, which is what such a turn always did.
//
// The transport is behind turnCredentialFetcher: the ask and its answer over
// core NATS here (natsTurnCredentialFetcher), and another way of carrying
// them changes only the fetcher.

// turnCredentialFetcher fetches the credential for task's turn: the token, or
// an error saying why there is none.
type turnCredentialFetcher interface {
	Fetch(ctx context.Context, task string) (string, error)
}

const (
	// turnCredentialFetchWindow bounds the whole wait: the turn is held at
	// most this long before it runs without a credential.
	turnCredentialFetchWindow = 10 * time.Second
	// turnCredentialFetchAttempt bounds one ask's wait for its answer. The
	// ask is sent again until the window ends, for a gateway whose
	// subscription is not up yet (a roll, a leadership change).
	turnCredentialFetchAttempt = 2 * time.Second
)

// errTurnCredentialRefused is the gateway's answer that there is none.
var errTurnCredentialRefused = errors.New("the gateway refused the turn's credential")

// natsTurnCredentialFetcher asks on lib.SessionTurnCredentialAskSubject(pod)
// and reads the answer on the pod's own reply namespace, the only subjects
// the bus grants a session for it.
type natsTurnCredentialFetcher struct {
	nc      *nats.Conn
	pod     string
	window  time.Duration
	attempt time.Duration
}

func (f natsTurnCredentialFetcher) Fetch(ctx context.Context, task string) (string, error) {
	if f.nc == nil {
		return "", errors.New("no bus connection")
	}
	data, err := lib.MarshalSessionTurnCredentialAsk(lib.SessionTurnCredentialAsk{Task: task})
	if err != nil {
		return "", err
	}
	window, attempt := f.window, f.attempt
	if window <= 0 {
		window = turnCredentialFetchWindow
	}
	if attempt <= 0 {
		attempt = turnCredentialFetchAttempt
	}
	reply := lib.SessionTurnCredentialReplySubject(f.pod, nuid.Next())
	sub, err := f.nc.SubscribeSync(reply)
	if err != nil {
		return "", fmt.Errorf("subscribing to the answer: %w", err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	ctx, cancel := context.WithTimeout(ctx, window)
	defer cancel()
	var last error // the last retryable refusal, reported if the window ends on it
	for {
		wait := attempt
		if dl, ok := ctx.Deadline(); ok && time.Until(dl) < wait {
			wait = time.Until(dl)
		}
		if wait <= 0 {
			if last != nil {
				return "", last
			}
			return "", context.DeadlineExceeded
		}
		if err := f.nc.PublishRequest(lib.SessionTurnCredentialAskSubject(f.pod), reply, data); err != nil {
			return "", fmt.Errorf("sending the ask: %w", err)
		}
		actx, acancel := context.WithTimeout(ctx, wait)
		token, err := readTurnCredentialAnswers(actx, sub, &last)
		acancel()
		switch {
		case token != "":
			return token, nil
		case err != nil:
			return "", err
		case ctx.Err() != nil:
			if last != nil {
				return "", last
			}
			return "", ctx.Err()
		}
		// No answer, or only refusals to retry, within the attempt: ask
		// again until the window ends.
	}
}

// readTurnCredentialAnswers reads answers until actx ends: the token, or a
// final refusal or an answer that can't be read as the error. A refusal
// marked retry is kept in *last and reading goes on, so a token answering an
// earlier ask that arrives in the same attempt is still taken. ("", nil) is
// an attempt that ended without either.
func readTurnCredentialAnswers(actx context.Context, sub *nats.Subscription, last *error) (string, error) {
	for {
		m, err := sub.NextMsgWithContext(actx)
		if err != nil {
			return "", nil
		}
		ans, err := lib.ParseSessionTurnCredentialAnswer(m.Data)
		if err != nil {
			return "", err
		}
		if ans.Token != "" {
			return ans.Token, nil
		}
		*last = fmt.Errorf("%w: %s", errTurnCredentialRefused, ans.Refused)
		if !ans.Retry {
			return "", *last
		}
	}
}

// turnCredentialFetcherFor is the adapter's fetcher: its own if a test set
// one, else the bus's for this pod.
func (a *adapter) turnCredentialFetcherFor() turnCredentialFetcher {
	if a.credFetcher != nil {
		return a.credFetcher
	}
	return natsTurnCredentialFetcher{nc: a.nc, pod: a.cfg.Addressee()}
}

// fetchTurnCredential is the due turn's credential, or "" when there is none
// to be had within the window; why is logged, the token never is.
func (a *adapter) fetchTurnCredential(ctx context.Context, task string) string {
	token, err := a.turnCredentialFetcherFor().Fetch(ctx, task)
	if err != nil {
		a.cfg.Logger.Warn("the turn was due a credential and none came; the turn runs without one", "task", task, "err", err)
		return ""
	}
	if err := lib.ValidateSessionTurnCredentialToken(token); err != nil {
		a.cfg.Logger.Warn("the fetched credential is not well formed; the turn runs without one", "task", task, "err", err)
		return ""
	}
	return token
}
