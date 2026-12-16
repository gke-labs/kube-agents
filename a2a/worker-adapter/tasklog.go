package workeradapter

// The logger of one task. Each log line of a task is written on it, so each
// line carries the task keys (docs/designs/profile-pod-telemetry.md, "The
// task keys") one time and passes none of them itself: the JSON handler
// writes a key that a line passes again a second time. The per-task Config's
// Logger is this logger. The values are the pod's environment, the
// dispatcher's message and the task's envelope, which the adapter does not
// verify: no reader may trust them.

import (
	"log/slog"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// withTaskKey is log with the task id. Each task gets its own from the pod's
// logger, so no key of an earlier task stays on it.
func withTaskKey(log *slog.Logger, task string) *slog.Logger {
	return log.With(lib.LogKeyTask, task)
}

// withEnvelopeKeys is log with the keys that the task's envelope holds: the
// correlationId, and the trigger's name and origin when its authority block
// names a trigger. A block that can't be read adds no trigger key, and no
// envelope adds no key.
func withEnvelopeKeys(log *slog.Logger, origin *lib.Envelope) *slog.Logger {
	if origin == nil {
		return log
	}
	log = log.With(lib.LogKeyCorrelationID, origin.CorrelationID)
	if trigger, err := capability.TriggerFromAuthority(origin.Authority); err == nil && trigger != nil {
		log = log.With(lib.LogKeyTrigger, trigger.Name, lib.LogKeyTriggerOrigin, trigger.Origin)
	}
	return log
}
