package lib

import (
	"fmt"
	"strings"
)

// The run claims (#4685, Track 7): who started a task chain (requester),
// whether this task is a human turn's own root task (interactive: never on
// a task below the turn, which carries the requester alone), and which user
// schedule a run belongs to (scheduledRun). The capability grant binds them
// and the task credential carries them to the broker, the way both carry a
// trigger.
// These are the shape checks every holder shares. Readers came first, so the
// gateway's mint (behind its default-off A2A_MINT_RUN_CLAIMS) never meets an
// older reader that refuses them.

// RequesterSubjectPrefix starts a requester's subject: the gateway's
// Pseudonymizer writes "hmac:" and the first 16 bytes of an HMAC-SHA256 under
// the install's salt, in lowercase hex.
const RequesterSubjectPrefix = "hmac:"

// requesterSubjectHexLen is the hex digits after the prefix.
const requesterSubjectHexLen = 32

// ScheduledRunOriginUser is the one origin a scheduled run may name: a user's
// schedule, which runs at its creator's tier with no trigger. A built-in
// schedule's run carries a Trigger instead.
const ScheduledRunOriginUser = "user"

// ValidateRequester checks a requester: backend is a backend token (a
// dot-free DNS-1123 label, the shape every gateway backend name takes), and
// subject is the gateway's pseudonym, "hmac:" plus 32 lowercase hex digits.
func ValidateRequester(backend, subject string) error {
	if !ValidSubjectToken(backend) {
		return fmt.Errorf("requester backend %q is not a dot-free DNS-1123 label", backend)
	}
	if !validPseudonym(subject) {
		return fmt.Errorf("requester subject is not %s plus %d lowercase hex digits", RequesterSubjectPrefix, requesterSubjectHexLen)
	}
	return nil
}

func validPseudonym(s string) bool {
	hex, ok := strings.CutPrefix(s, RequesterSubjectPrefix)
	if !ok || len(hex) != requesterSubjectHexLen {
		return false
	}
	for i := 0; i < len(hex); i++ {
		c := hex[i]
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
			return false
		}
	}
	return true
}

// ValidateScheduledRun checks a scheduled run: origin is "user", and schedule
// is "<namespace>/<name>", both dot-free DNS-1123 labels, as a trigger's
// schedule name is.
func ValidateScheduledRun(origin, schedule string) error {
	if origin != ScheduledRunOriginUser {
		return fmt.Errorf("scheduled run origin %q is not %q", origin, ScheduledRunOriginUser)
	}
	ns, name, ok := strings.Cut(schedule, "/")
	if !ok || !ValidSubjectToken(ns) || !ValidSubjectToken(name) {
		return fmt.Errorf("scheduled run schedule %q is not <namespace>/<name> of dot-free DNS-1123 labels", schedule)
	}
	return nil
}

// ValidateReportRun checks a report run (#7950): the scheduled built-in run a
// task below it belongs to, by the run's own task id and the report stream its
// trigger binds. Both are dot-free DNS-1123 labels: a task id is one (the
// report store names a run's records by it), and so is a stream (an audit id).
func ValidateReportRun(task, stream string) error {
	if !ValidSubjectToken(task) {
		return fmt.Errorf("report run task %q is not a dot-free DNS-1123 label", task)
	}
	if !ValidSubjectToken(stream) {
		return fmt.Errorf("report run stream %q is not a dot-free DNS-1123 label", stream)
	}
	return nil
}
