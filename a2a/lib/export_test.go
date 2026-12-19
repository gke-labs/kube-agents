package lib

import (
	"testing"
	"time"
)

// SetPublishResendLimit shortens the limit a publish and its resends run
// inside, for the test that runs and its subtests.
func SetPublishResendLimit(t *testing.T, d time.Duration) {
	t.Helper()
	t.Setenv(swapsPackageStateEnv, "1")
	was := publishResendLimit
	publishResendLimit = d
	t.Cleanup(func() { publishResendLimit = was })
}

// PublishConnPoll is how often a waiting publish reads its connection.
const PublishConnPoll = publishConnPoll
