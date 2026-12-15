package lib

// The one name of each task key of a log line (docs/designs/profile-pod-telemetry.md, "The task keys").
const (
	LogKeyTask          = "task"
	LogKeyJTI           = "jti"
	LogKeyProfile       = "profile"
	LogKeyTier          = "tier"
	LogKeyTrigger       = "trigger"
	LogKeyTriggerOrigin = "triggerOrigin"
	LogKeyCorrelationID = "correlationId"
)
