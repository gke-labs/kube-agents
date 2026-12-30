package gateway

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"time"

	apierrors "k8s.io/apimachinery/pkg/api/errors"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// The session turn credential (#5624, Track 7): a claims-only credential-proxy
// credential (taskcred.ClaimsOnly) the gateway mints for a person's own turn
// on the conversation's own session pod, signed with the session-signing key
// the operator mounts on the gateway alone, and carried on the turn's
// submission as a sessionTurnCredential part. The session worker writes it to
// CREDENTIAL_PROXY_SESSION_TOKEN_FILE for that turn only and removes it at the
// turn's end; the broker's session gate (credential_proxy.py,
// SessionTurnGate) verifies it with the public half and binds it to the
// caller's pod, pod UID and the session profile. It grants nothing yet: a
// bound one admits its caller as the session role is admitted without one.

// sessionTurnCredentialPod is the session pod a turn's credential would bind:
// the pod the record already runs for the turn's addressee, a reused pod
// (PodName) or the warm pod this turn claimed (warmClaim). "" is a turn whose
// pod is spawned after its submission is on the bus (ensureSessionPod), which
// has no UID yet to bind: its submission carries the due marker instead, and
// the pod asks for the credential once it runs (session_credential_fetch.go).
func sessionTurnCredentialPod(rec *SessionRecord, addressee string) string {
	switch {
	case addressee == "":
		return ""
	case rec.PodName == addressee:
		return rec.PodName
	case rec.warmClaim == addressee:
		return rec.warmClaim
	}
	return ""
}

// credentialsSessionTurn is whether a turn is held to its requester's tier
// as a credentialed one (startTaskWith's credentialed): it qualifies for a
// session turn credential and its requester's tier is one a turn runs at.
func (g *Gateway) credentialsSessionTurn(ts taskStart, ownSession bool) bool {
	return g.mintsSessionTurnCredential(ts, ownSession) && capability.IsInteractiveProfileTier(g.tierOf(ts.Requester))
}

// mintsSessionTurnCredential says ts is a turn the gateway mints a session
// turn credential for, every one of these holding:
//   - the run claims' mint is armed (Config.MintRunClaims), and the session
//     pods have the cluster view (Config.SessionClusterView), without which
//     a pod has no broker to present it to and no tmpfs to keep it on;
//   - the session-signing seed is mounted (Config.SessionSigningSeedFile);
//   - the task goes to the conversation's own session pod (no route, and
//     ownSession);
//   - it is a human turn's own task: no role (never a child or a wake), no
//     via, and nothing marks it below a scheduled run;
//   - its requester came in through a door a person speaks through and is a
//     verified human's, as runClaimsFor holds a profile task's to
//     (mintsRunClaims, lib.ValidateRequester): never the console or the A2A
//     doors, and never a trigger.
func (g *Gateway) mintsSessionTurnCredential(ts taskStart, ownSession bool) bool {
	if !g.cfg.MintRunClaims || !g.cfg.SessionClusterView || g.cfg.SessionSigningSeedFile == "" {
		return false
	}
	if ts.Route != nil || !ownSession {
		return false
	}
	if ts.Role != "" || ts.Authority.Via != nil || ts.Scheduled {
		return false
	}
	if !g.platformAllowsRequester(ts.Requester) {
		return false
	}
	return mintsRunClaims(ts.Requester.Backend) && lib.ValidateRequester(ts.Requester.Backend, ts.Requester.Subject) == nil
}

// sessionTurnCredential mints ts's session turn credential and returns it as
// the part its submission carries, with its jti and expiry for the turn's
// entry (TaskRef.SessionCredential), or false and nothing. Every way it mints
// nothing is logged, and the turn runs as before, without the credential.
//
// The claims are the turn's task id, the session profile, the requester's
// tier at turn start (tierOf), the session pod and the UID the API server
// gives it now, the requester and interactive, and nothing else. It expires
// at the turn's deadline (Config.TaskDeadline) plus the clock skew the
// verifiers allow, as the dispatcher's task credentials do, capped at the
// lifetime ceiling from now (Config.TaskCredentialMaxLifetime), so the broker
// never refuses it as too long-lived.
//
// The seed is read afresh on every mint and zeroed once it is parsed, so a
// rotated Secret's new key is used at the next turn and none is kept in the
// gateway between turns. The token is never logged: the mint is logged by
// its jti, read back with the key's public half before it is used.
func (g *Gateway) sessionTurnCredential(ctx context.Context, rec *SessionRecord, ts taskStart, taskID, correlationID, addressee string, now time.Time) (lib.Part, SessionCredentialRef, bool) {
	part, ref, ok, _ := g.sessionTurnCredentialFor(ctx, rec, ts.Requester, taskID, correlationID, addressee, now, now)
	return part, ref, ok
}

// sessionTurnCredentialFor is sessionTurnCredential given the turn's
// requester alone, which is all of the turn it reads: the mint at submission
// and the mint a session pod asks for once it runs (#7878,
// handleSessionCredentialAsk) are one code path.
//
// The expiry runs from start, the turn's start; now is the time the minted
// token is read back at. They are one instant at submission, and differ when
// a pod asks after it started. It returns the part, its record, whether it
// minted, and whether a failure is one the next ask may not meet (retry): the pod's UID read failed in a way that passes (sessionPodUIDTransient).
// Every other failure is final. correlationID is the turn's, for the log lines.
func (g *Gateway) sessionTurnCredentialFor(ctx context.Context, rec *SessionRecord, requester TaskRequester, taskID, correlationID, addressee string, now, start time.Time) (lib.Part, SessionCredentialRef, bool, bool) {
	pod := sessionTurnCredentialPod(rec, addressee)
	if pod == "" {
		g.log.Info("no session turn credential at submission: the turn's session pod is started after it, so the turn is marked due and its pod asks once it runs",
			lib.LogKeyTask, taskID, correlationAttr(correlationID), "conversation", rec.Key)
		return lib.Part{}, SessionCredentialRef{}, false, false
	}
	if g.cfg.TaskCredentialMaxLifetimeInvalid != nil {
		g.log.Error("no session turn credential: the credential lifetime ceiling is unusable",
			lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", g.cfg.TaskCredentialMaxLifetimeInvalid)
		return lib.Part{}, SessionCredentialRef{}, false, false
	}
	tier := g.tierOf(requester)
	if !capability.IsInteractiveProfileTier(tier) {
		g.log.Warn("no session turn credential: the requester's tier is not one a person holds", lib.LogKeyTask, taskID, correlationAttr(correlationID), lib.LogKeyTier, tier)
		return lib.Part{}, SessionCredentialRef{}, false, false
	}
	if g.spawner == nil {
		g.log.Warn("no session turn credential: no spawner to read the session pod's UID", lib.LogKeyTask, taskID, correlationAttr(correlationID), "pod", pod)
		return lib.Part{}, SessionCredentialRef{}, false, false
	}
	uid, err := g.spawner.SessionPodUID(ctx, pod)
	if err != nil {
		g.log.Warn("no session turn credential: the session pod's UID could not be read", lib.LogKeyTask, taskID, correlationAttr(correlationID), "pod", pod, "err", err)
		return lib.Part{}, SessionCredentialRef{}, false, sessionPodUIDTransient(err)
	}
	maxLifetime := g.cfg.TaskCredentialMaxLifetime
	if maxLifetime <= 0 {
		maxLifetime = taskcred.DefaultMaxLifetime
	}
	deadline := g.cfg.TaskDeadline
	if deadline <= 0 {
		deadline = defaultTaskDeadline
	}
	expires := start.Add(deadline).Add(taskcred.Skew)
	if limit := start.Add(maxLifetime); expires.After(limit) {
		expires = limit
	}
	credRequester := taskcred.Requester{Backend: requester.Backend, Subject: requester.Subject}
	token, pub, err := mintSessionTurnCredential(g.cfg.SessionSigningSeedFile, taskcred.Claims{
		Task: taskID, Profile: sessionProfile, Tier: string(tier), Pod: pod, PodUID: uid,
		Audience: taskcred.AudienceCredentialProxy, Expires: expires,
		Requester: &credRequester, Interactive: true,
	})
	if err != nil {
		g.log.Error("no session turn credential: the mint failed", lib.LogKeyTask, taskID, correlationAttr(correlationID), "pod", pod, "err", err)
		return lib.Part{}, SessionCredentialRef{}, false, false
	}
	keys, err := taskcred.ParseSessionKeys(pub)
	if err != nil {
		g.log.Error("no session turn credential: the session-signing public key", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		return lib.Part{}, SessionCredentialRef{}, false, false
	}
	back, err := taskcred.VerifySessionWith(token, keys, now, maxLifetime, taskcred.Skew, func(tier string) bool { return capability.IsUnattendedProfileTier(capability.Tier(tier)) })
	if err != nil {
		g.log.Error("no session turn credential: it does not read back", lib.LogKeyTask, taskID, correlationAttr(correlationID), "pod", pod, "err", err)
		return lib.Part{}, SessionCredentialRef{}, false, false
	}
	part, err := lib.SessionTurnCredentialPart(lib.SessionTurnCredential{Token: token})
	if err != nil {
		g.log.Error("no session turn credential: the part could not be built", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		return lib.Part{}, SessionCredentialRef{}, false, false
	}
	g.log.Info("session turn credential minted", lib.LogKeyTask, taskID, correlationAttr(correlationID), "pod", pod, "podUid", uid,
		lib.LogKeyTier, tier, lib.LogKeyJTI, back.ID, "expires", back.Expires)
	return part, SessionCredentialRef{ID: back.ID, Expires: back.Expires.Unix()}, true, false
}

// mintSessionTurnCredential reads the session-signing seed at path, signs c
// with it, and returns the token and the key's public half. The seed's bytes
// are zeroed and the key pair wiped on every way out, so neither outlives
// the mint.
func mintSessionTurnCredential(path string, c taskcred.Claims) (token, public string, err error) {
	seed, err := os.ReadFile(filepath.Clean(path))
	if err != nil {
		return "", "", fmt.Errorf("%s: read the session-signing seed: %w", EnvSessionSigningSeedFile, err)
	}
	defer clear(seed)
	kp, err := taskcred.ParseSigningKey(bytes.TrimSpace(seed))
	if err != nil {
		// The error names the seed's kind, never its bytes.
		return "", "", fmt.Errorf("%s: %w", EnvSessionSigningSeedFile, err)
	}
	defer kp.Wipe()
	public, err = kp.PublicKey()
	if err != nil {
		return "", "", fmt.Errorf("%s: the session-signing key: %w", EnvSessionSigningSeedFile, err)
	}
	token, err = taskcred.Mint(kp, c)
	if err != nil {
		return "", "", err
	}
	return token, public, nil
}

// SessionCredentialRef is the jti and the expiry (Unix seconds) of the
// session turn credential a turn's submission carried or its pod fetched, kept on the turn's
// entry so its end can be published (publishSessionTurnEnd).
type SessionCredentialRef struct {
	ID      string `json:"jti"`
	Expires int64  `json:"exp"`
}

// publishSessionTurnEnd publishes the end of taskID's turn, when it has a
// session turn credential (carried on its submission or fetched by its pod), so the broker refuses that
// credential from now on though it has not expired (lib.SessionTurnEnd). It
// runs from logTaskTerminal, the one place every terminal path a task's own
// end takes is logged, so a turn ending any way publishes. The mark is
// cleared on the entry once the server has the record
// (lib.Client.PublishSessionTurnEnd waits for that), so the next record
// write drops it and a second path to the same end (the heal, then the
// relay) publishes at most once more, which the broker takes as it took the
// first. A publish that fails, the bus down included, is logged and the turn
// ends as it would have; the mark stays, so a later path to the end tries
// again (another terminal, or the trim, publishTrimmedSessionTurnEnds), and
// the credential still expires at its turn's deadline.
func (g *Gateway) publishSessionTurnEnd(rec *SessionRecord, taskID string) {
	for i := range rec.Tasks {
		ref := &rec.Tasks[i]
		if ref.ID != taskID {
			continue
		}
		// An ended turn is due nothing: a pod's late ask for it is refused
		// (handleSessionCredentialAsk), so nothing minted after this end
		// escapes it (#7878).
		ref.SessionCredentialDue = false
		if ref.SessionCredential == nil {
			return
		}
		cred := *ref.SessionCredential
		if g.client == nil {
			g.log.Warn("session turn end not published: no bus client", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), lib.LogKeyJTI, cred.ID)
			return
		}
		if err := g.client.PublishSessionTurnEnd(cred.ID, time.Unix(cred.Expires, 0)); err != nil {
			g.log.Error("session turn end not published; the credential stays good until it expires",
				lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), lib.LogKeyJTI, cred.ID, "expires", cred.Expires, "err", err)
			return
		}
		ref.SessionCredential = nil
		g.log.Info("session turn end published", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), lib.LogKeyJTI, cred.ID)
		return
	}
}

// sessionCredentialsHeld is each entry of rec that still holds an
// unpublished session turn credential, by task id.
func sessionCredentialsHeld(rec *SessionRecord) map[string]SessionCredentialRef {
	var held map[string]SessionCredentialRef
	for _, ref := range rec.Tasks {
		if ref.SessionCredential == nil {
			continue
		}
		if held == nil {
			held = map[string]SessionCredentialRef{}
		}
		held[ref.ID] = *ref.SessionCredential
	}
	return held
}

// publishTrimmedSessionTurnEnds publishes the end of each turn trimHistory
// dropped while it still held an unpublished credential, and returns the
// ids of those whose publish failed. A dropped entry is never live
// (trimHistory keeps those), so its terminal may never be logged once the
// record no longer lists it, and without this its credential would last
// until its turn's deadline. A credential already past its expiry and the
// skew at now needs no end, and is not published. entries are the record's
// entries from before the trim, for the correlation id of a log line.
func (g *Gateway) publishTrimmedSessionTurnEnds(held map[string]SessionCredentialRef, entries []TaskRef, dropped []string, now time.Time) map[string]bool {
	var failed map[string]bool
	for _, id := range dropped {
		cred, ok := held[id]
		if !ok {
			continue
		}
		if time.Unix(cred.Expires, 0).Add(taskcred.Skew).Before(now) {
			continue
		}
		var err error
		if g.client == nil {
			err = errors.New("no bus client")
		} else {
			err = g.client.PublishSessionTurnEnd(cred.ID, time.Unix(cred.Expires, 0))
		}
		if err != nil {
			g.log.Error("trimmed session turn end not published; the entry is kept so a later trim tries again",
				lib.LogKeyTask, id, correlationAttr(correlationIn(entries, id)), lib.LogKeyJTI, cred.ID, "expires", cred.Expires, "err", err)
			if failed == nil {
				failed = map[string]bool{}
			}
			failed[id] = true
			continue
		}
		g.log.Info("trimmed session turn end published", lib.LogKeyTask, id, correlationAttr(correlationIn(entries, id)), lib.LogKeyJTI, cred.ID)
	}
	return failed
}

// keepUnpublished puts back, in their places, the entries trimHistory
// dropped from untrimmed whose session turn end failed to publish
// (publishTrimmedSessionTurnEnds), so their marks stay and the next trim
// tries again, and returns the ids that stay dropped. The history runs over
// its cap by those entries until then; each leaves at its credential's
// expiry at the latest.
func (rec *SessionRecord) keepUnpublished(untrimmed []TaskRef, dropped []string, failed map[string]bool) []string {
	if len(failed) == 0 {
		return dropped
	}
	kept := make(map[string]bool, len(rec.Tasks))
	for _, ref := range rec.Tasks {
		kept[ref.ID] = true
	}
	tasks := make([]TaskRef, 0, len(rec.Tasks)+len(failed))
	for _, ref := range untrimmed {
		if kept[ref.ID] || failed[ref.ID] {
			tasks = append(tasks, ref)
		}
	}
	rec.Tasks = tasks
	stay := make([]string, 0, len(dropped))
	for _, id := range dropped {
		if !failed[id] {
			stay = append(stay, id)
		}
	}
	return stay
}

// heartbeatsSessionTurnEnds says this gateway publishes the session turn end
// heartbeat: it has a bus client and the session-signing seed is configured,
// the one switch without which it never mints a session turn credential
// (mintsSessionTurnCredential). It runs from RunWith, so only the replica
// leading the election (or an unelected gateway) publishes, and it stops
// with the run, on a lost lease included: a standby keeping the broker fresh
// would hide the leader being cut off.
func (g *Gateway) heartbeatsSessionTurnEnds() bool {
	return g.client != nil && g.cfg.SessionSigningSeedFile != ""
}

// sessionTurnEndHeartbeatFallbackSource names a replica with neither a pod
// name nor a host name.
const sessionTurnEndHeartbeatFallbackSource = "gateway"

// sessionTurnEndHeartbeatSource is the heartbeat's source: this replica's
// pod name, else its host name.
func (g *Gateway) sessionTurnEndHeartbeatSource() string {
	if g.cfg.PodName != "" {
		return g.cfg.PodName
	}
	if h, err := os.Hostname(); err == nil && h != "" {
		return h
	}
	return sessionTurnEndHeartbeatFallbackSource
}

// sessionTurnEndHeartbeatLoop publishes the session turn end heartbeat
// (lib.SessionTurnEndHeartbeat) at once and then every interval until ctx
// ends, naming this replica and its term (Registry.Epoch). The broker's
// revocation process refuses every session credential while it hears none,
// and takes a change of source or term as a gap. A publish that fails is
// logged when the failures start and when they stop.
func (g *Gateway) sessionTurnEndHeartbeatLoop(ctx context.Context) {
	every := g.heartbeatEvery
	if every <= 0 {
		every = lib.SessionTurnEndHeartbeatInterval
	}
	source := g.sessionTurnEndHeartbeatSource()
	t := time.NewTicker(every)
	defer t.Stop()
	failing := false
	for {
		var term uint64
		if g.reg != nil {
			term = g.reg.Epoch()
		}
		err := g.client.PublishSessionTurnEndHeartbeat(source, term, time.Now())
		switch {
		case err != nil && !failing:
			failing = true
			g.log.Warn("session turn end heartbeat not published; the broker refuses session credentials while it hears none", "err", err)
		case err == nil && failing:
			failing = false
			g.log.Info("session turn end heartbeat published again")
		}
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

// sessionPodUIDTransient reports whether a failed UID read may pass. Only a
// pod that will never run is final: one the API says is gone or forbidden,
// or one sessionPodUID judged not a live session pod (errSessionPodGone).
// Everything else may pass and is asked again: a pod not running yet, and
// any failed call (a timeout, a throttle, a server error, a refused or reset
// connection while the API server restarts).
func sessionPodUIDTransient(err error) bool {
	return err != nil && !errors.Is(err, errSessionPodGone) &&
		!apierrors.IsNotFound(err) && !apierrors.IsForbidden(err) && !apierrors.IsGone(err)
}
