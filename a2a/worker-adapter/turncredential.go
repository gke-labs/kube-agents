package workeradapter

import (
	"context"
	"encoding/json"
	"errors"
	"io/fs"
	"log/slog"
	"os"
	"slices"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// turnCredentialMode is the session turn credential file's mode: the
// adapter writes it once, and the broker client in the turn's tools only
// reads it.
const turnCredentialMode fs.FileMode = 0o400

// beginTurnCredential is a session turn's credential, set up before the turn
// runs (Config.TurnCredentialFile), and returns what removes it. Any file
// already at the path is removed first, so a turn without the part, or one
// whose part is refused, runs with no file. A turn whose submission carries a
// sessionTurnCredential part gets its token written there, mode 0400, and
// the path named in its harness's environment as
// CREDENTIAL_PROXY_SESSION_TOKEN_FILE. A turn with neither the part nor a
// fetched credential (below) gets no such variable:
// the pod's own value is withheld, so the turn's harness environment is what
// it was before the file existed. The name is its own, not the profile task
// token's CREDENTIAL_PROXY_TASK_TOKEN_FILE, which the broker client takes to
// mean a profile task (task_mode); that one is withheld from every session
// turn too.
//
// The token is never logged. A part that can't be read is logged by its
// error, which never quotes the token, and the turn runs as one without it:
// the broker gives a call with no credential nothing it would not give the
// session anyway.
//
// A turn without the part whose submission carries the due marker
// (lib.SessionTurnCredentialDue: its pod started after the submission, #7878)
// asks the gateway for its credential first (fetchTurnCredential), within a
// bounded wait, and writes what it gets the same way.
func (a *adapter) beginTurnCredential(ctx context.Context, origin *lib.Envelope) func() {
	path := a.cfg.TurnCredentialFile
	if path == "" {
		return func() {}
	}
	log := a.cfg.Logger
	removeTurnCredential(path, log)
	a.cfg.HarnessEnv = withoutEnv(withoutEnv(a.cfg.HarnessEnv, EnvCredentialProxySessionToken), EnvCredentialProxyTaskToken)
	if origin == nil {
		return func() {}
	}
	var m lib.Message
	if json.Unmarshal(origin.Payload, &m) != nil {
		// Not a message: the run refuses it with nothing to execute.
		return func() {}
	}
	cred, ok, err := lib.SessionTurnCredentialOf(m.Parts)
	switch {
	case err != nil:
		log.Warn("the turn's credential part can't be read; the turn runs without a credential", "task", origin.TaskID, "err", err)
		return func() {}
	case !ok:
		due, derr := lib.SessionTurnCredentialDueOf(m.Parts)
		if derr != nil {
			log.Warn("the turn's due marker can't be read; the turn runs without a credential", "task", origin.TaskID, "err", derr)
			return func() {}
		}
		if !due {
			return func() {}
		}
		if cred.Token = a.fetchTurnCredential(ctx, origin.TaskID); cred.Token == "" {
			return func() {}
		}
	}
	if err := writeTurnCredential(path, cred.Token); err != nil {
		log.Error("could not write the turn's credential; the turn runs without it", "task", origin.TaskID, "err", err)
		removeTurnCredential(path, log)
		return func() {}
	}
	a.cfg.HarnessEnv = append(a.cfg.HarnessEnv, EnvCredentialProxySessionToken+"="+path)
	return func() { removeTurnCredential(path, log) }
}

// writeTurnCredential creates path afresh with the token. O_EXCL refuses
// anything already there, a link included, so the token only ever lands in a
// file this call made.
func writeTurnCredential(path, token string) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, turnCredentialMode) // #nosec G304 -- the pod's own tmpfs path, from CREDENTIAL_PROXY_SESSION_TOKEN_FILE
	if err != nil {
		return err
	}
	_, werr := f.WriteString(token)
	return errors.Join(werr, f.Close())
}

// removeTurnCredential removes the turn credential file. A missing file is
// the usual case; any other failure is logged, and the next turn's harness
// is still not told the path unless that turn writes it afresh.
func removeTurnCredential(path string, log *slog.Logger) {
	if path == "" {
		return
	}
	if err := os.Remove(path); err != nil && !errors.Is(err, fs.ErrNotExist) {
		log.Error("could not remove the turn credential file", "err", err)
	}
}

// withoutEnv is env without key. A nil env is the process's own
// environment, which the harness would inherit, so it is filtered too.
func withoutEnv(env []string, key string) []string {
	if env == nil {
		env = os.Environ()
	}
	return slices.DeleteFunc(slices.Clone(env), func(kv string) bool {
		return strings.HasPrefix(kv, key+"=")
	})
}
