package capability

import "github.com/gke-labs/kube-agents/a2a/lib"

// Requester is the verified human who started a task chain (#4685, Track 7):
// Backend names the gateway backend the turn came in on, and Subject is that
// sender's install-salted pseudonym (the gateway's Pseudonymizer). A grant
// binds it as it binds a Trigger, and the task credential carries the same
// shape (taskcred.Requester).
type Requester struct {
	Backend string `json:"backend"`
	Subject string `json:"subject"`
}

func (r *Requester) validate() error { return lib.ValidateRequester(r.Backend, r.Subject) }

// equal reports whether r and o name the same requester, nil equal only to nil.
func (r *Requester) equal(o *Requester) bool {
	if r == nil || o == nil {
		return r == nil && o == nil
	}
	return *r == *o
}

// ScheduledRun is the user schedule a run belongs to (#4685, Track 7): Origin
// is "user" and Schedule is "<namespace>/<name>". A built-in schedule's run
// carries a Trigger instead, so a grant never binds both.
type ScheduledRun struct {
	Origin   string `json:"origin"`
	Schedule string `json:"schedule"`
}

func (s *ScheduledRun) validate() error { return lib.ValidateScheduledRun(s.Origin, s.Schedule) }

// equal reports whether s and o name the same scheduled run, nil equal only to nil.
func (s *ScheduledRun) equal(o *ScheduledRun) bool {
	if s == nil || o == nil {
		return s == nil && o == nil
	}
	return *s == *o
}

// RunClaims are the run claims a profile.run request names, each of which
// must equal the grant's, as the request's Trigger must. The zero value names
// none: against a grant binding none it is checked equal, and against a grant
// binding some it is permitted unchecked (PermitsProfile's downgrade).
type RunClaims struct {
	Requester    *Requester
	Interactive  bool
	ScheduledRun *ScheduledRun
}

// none reports whether c names no run claim at all.
func (c RunClaims) none() bool {
	return c.Requester == nil && !c.Interactive && c.ScheduledRun == nil
}

// runClaims are the run claims e binds.
func (e Entry) runClaims() RunClaims {
	return RunClaims{Requester: e.Requester, Interactive: e.Interactive, ScheduledRun: e.ScheduledRun}
}
