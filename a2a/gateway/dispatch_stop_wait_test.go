package gateway

import (
	"context"
	"testing"
	"time"
)

// A stop record sent while the bus is down waits for a connection no longer
// than the gateway's own bound (dispatchStopWait), not the library's whole
// resend limit: the stop paths that call it, the trigger stop handler among
// them, have no deadline short enough of their own.
func TestAStopRecordWaitsNoLongerThanItsBoundWhileTheBusIsDown(t *testing.T) {
	was := dispatchStopWait
	dispatchStopWait = 300 * time.Millisecond
	t.Cleanup(func() { dispatchStopWait = was })

	srv := startServer(t)
	r := startRigOn(t, srv.ClientURL(), nil, nil)
	srv.Shutdown()
	srv.WaitForShutdown()
	waitFor(t, "the gateway's client to see the bus go", func() bool { return !r.client.Connected() })

	start := time.Now()
	r.g.publishDispatchStop(context.Background(), TaskRef{ID: "task-stop-wait", Addressee: "fleet-audit", Tier: "read"})
	took := time.Since(start)

	if took < dispatchStopWait || took > dispatchStopWait+5*time.Second {
		t.Fatalf("the stop record took %s with the bus down, want about %s", took, dispatchStopWait)
	}
}
