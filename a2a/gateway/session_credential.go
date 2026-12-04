package gateway

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"time"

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
// has no UID yet to bind, so it gets none.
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
	return mintsRunClaims(ts.Requester.Backend) && lib.ValidateRequester(ts.Requester.Backend, ts.Requester.Subject) == nil
}

// sessionTurnCredential mints ts's session turn credential and returns it as
// the part its submission carries, or false and nothing. Every way it mints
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
func (g *Gateway) sessionTurnCredential(ctx context.Context, rec *SessionRecord, ts taskStart, taskID, addressee string, now time.Time) (lib.Part, bool) {
	pod := sessionTurnCredentialPod(rec, addressee)
	if pod == "" {
		g.log.Info("no session turn credential: the turn's session pod is started after its submission, so there is no pod UID to bind",
			"taskId", taskID, "conversation", rec.Key)
		return lib.Part{}, false
	}
	if g.cfg.TaskCredentialMaxLifetimeInvalid != nil {
		g.log.Error("no session turn credential: the credential lifetime ceiling is unusable",
			"taskId", taskID, "err", g.cfg.TaskCredentialMaxLifetimeInvalid)
		return lib.Part{}, false
	}
	tier := g.tierOf(ts.Requester)
	if !capability.IsInteractiveProfileTier(tier) {
		g.log.Warn("no session turn credential: the requester's tier is not one a person holds", "taskId", taskID, "tier", tier)
		return lib.Part{}, false
	}
	if g.spawner == nil {
		g.log.Warn("no session turn credential: no spawner to read the session pod's UID", "taskId", taskID, "pod", pod)
		return lib.Part{}, false
	}
	uid, err := g.spawner.SessionPodUID(ctx, pod)
	if err != nil {
		g.log.Warn("no session turn credential: the session pod's UID could not be read", "taskId", taskID, "pod", pod, "err", err)
		return lib.Part{}, false
	}
	maxLifetime := g.cfg.TaskCredentialMaxLifetime
	if maxLifetime <= 0 {
		maxLifetime = taskcred.DefaultMaxLifetime
	}
	deadline := g.cfg.TaskDeadline
	if deadline <= 0 {
		deadline = defaultTaskDeadline
	}
	expires := now.Add(deadline).Add(taskcred.Skew)
	if limit := now.Add(maxLifetime); expires.After(limit) {
		expires = limit
	}
	requester := taskcred.Requester{Backend: ts.Requester.Backend, Subject: ts.Requester.Subject}
	token, pub, err := mintSessionTurnCredential(g.cfg.SessionSigningSeedFile, taskcred.Claims{
		Task: taskID, Profile: sessionProfile, Tier: string(tier), Pod: pod, PodUID: uid,
		Audience: taskcred.AudienceCredentialProxy, Expires: expires,
		Requester: &requester, Interactive: true,
	})
	if err != nil {
		g.log.Error("no session turn credential: the mint failed", "taskId", taskID, "pod", pod, "err", err)
		return lib.Part{}, false
	}
	keys, err := taskcred.ParseSessionKeys(pub)
	if err != nil {
		g.log.Error("no session turn credential: the session-signing public key", "taskId", taskID, "err", err)
		return lib.Part{}, false
	}
	back, err := taskcred.VerifySession(token, keys, now, maxLifetime, taskcred.Skew)
	if err != nil {
		g.log.Error("no session turn credential: it does not read back", "taskId", taskID, "pod", pod, "err", err)
		return lib.Part{}, false
	}
	part, err := lib.SessionTurnCredentialPart(lib.SessionTurnCredential{Token: token})
	if err != nil {
		g.log.Error("no session turn credential: the part could not be built", "taskId", taskID, "err", err)
		return lib.Part{}, false
	}
	g.log.Info("session turn credential minted", "taskId", taskID, "pod", pod, "podUid", uid,
		"tier", tier, "jti", back.ID, "expires", back.Expires)
	return part, true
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
