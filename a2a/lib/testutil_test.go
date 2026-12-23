package lib

import (
	"context"
	"fmt"
	"io"
	"net"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/internal/bustest"
	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

const (
	// holdPortReleaseIterations is the number of hold/release/rebind cycles run
	// by TestHoldPortReleasesSocketBeforeReturn to exercise listener-close
	// synchronization with the accept goroutine.
	holdPortReleaseIterations = 200
	holdPortDialTimeout       = 5 * time.Second
	loopbackNetwork           = "tcp"
	loopbackAddrFmt           = "127.0.0.1:%d"
)

// runJetStreamServer starts a real nats-server with JetStream on a random port.
// storeDir persists across restarts of the same test so the restart assertion
// can bring the stream back. The server is shut down at cleanup, and the
// cleanup waits for it: registered after the caller's t.TempDir(), it runs
// before that directory is removed, so JetStream is no longer writing to it.
// A server still running there failed TempDir's RemoveAll with "directory not
// empty". Shutting down again after a test stopped the server itself is a
// no-op.
func runJetStreamServer(t *testing.T, port int, storeDir string, mutate func(*natsserver.Options)) *natsserver.Server {
	t.Helper()
	opts := &natsserver.Options{
		Host:      "127.0.0.1",
		Port:      port,
		JetStream: true,
		StoreDir:  storeDir,
		NoLog:     true,
		NoSigs:    true,
	}
	if mutate != nil {
		mutate(opts)
	}
	s, err := natsserver.NewServer(opts)
	if err != nil {
		t.Fatalf("NewServer: %v", err)
	}
	go s.Start()
	t.Cleanup(func() {
		s.Shutdown()
		s.WaitForShutdown()
	})
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	return s
}

// startServer is the common case: random port, per-test store dir, shutdown on
// cleanup.
func startServer(t *testing.T) *natsserver.Server {
	t.Helper()
	return runJetStreamServer(t, -1, t.TempDir(), nil)
}

// provisionTasksStream creates the TASKS stream the way W2's deployment will:
// one limits-retention stream over a2a.tasks.>.
func provisionTasksStream(t *testing.T, url string) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("jetstream: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, err = js.CreateOrUpdateStream(ctx, jetstream.StreamConfig{
		Name:      "TASKS",
		Subjects:  []string{"a2a.tasks.>"},
		Retention: jetstream.LimitsPolicy,
		MaxAge:    72 * time.Hour,
	})
	if err != nil {
		t.Fatalf("create TASKS stream: %v", err)
	}
}

// provisionProfileSubmitStream creates PROFILE_SUBMITS as the provision
// script does: a2a.submit.>, one message per subject.
func provisionProfileSubmitStream(t *testing.T, url string) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("jetstream: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if _, err := js.CreateOrUpdateStream(ctx, jetstream.StreamConfig{
		Name:              ProfileSubmitStream,
		Subjects:          []string{SubmitSubjectPrefix + ">"},
		Retention:         jetstream.LimitsPolicy,
		MaxAge:            72 * time.Hour,
		MaxMsgsPerSubject: 1,
		AllowDirect:       true,
	}); err != nil {
		t.Fatalf("create %s stream: %v", ProfileSubmitStream, err)
	}
}

// publishRaw injects arbitrary bytes onto a subject, bypassing the library's
// emit validation — how a foreign or hostile publisher looks to a consumer.
func publishRaw(t *testing.T, url, subject string, data []byte) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("jetstream: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if _, err := js.Publish(ctx, subject, data); err != nil {
		t.Fatalf("publish raw: %v", err)
	}
}

// waitFor polls until cond is true or the deadline passes.
func waitFor(t *testing.T, d time.Duration, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(d)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

func testCtx(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	t.Cleanup(cancel)
	return ctx
}

// holdPort binds a stopped server's port and holds it until release, closing
// every connection it accepts. A client's dial then connects and its NATS
// handshake fails, which costs a reconnect attempt as a refused dial does, so
// the client fails as it would against a dead bus. Left unbound for the outage,
// the port is free for another server to take: go test ./... runs other
// packages' test servers in parallel processes, and the kernel can hand a
// freed port to the next bind to port 0. A client reconnecting then reaches that server instead of failing
// (#8931). The same hold as the worker adapter's restartableBus.stop.
//
// Call release right before starting the replacement server on the port; it
// waits for the accept goroutine to exit so the socket is closed and the port
// is free on return. It is also registered as a cleanup and is safe to call
// twice. Call holdPort right after the server's WaitForShutdown: the port is
// free for the microseconds between them, and a server that takes it in that
// gap fails this bind with a clear message rather than leaving the test to
// time out.
func holdPort(t *testing.T, port int) (release func()) {
	t.Helper()
	l, err := net.Listen(loopbackNetwork, fmt.Sprintf(loopbackAddrFmt, port))
	if err != nil {
		t.Fatalf("hold port %d while the server is down: %v", port, err)
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			c, err := l.Accept()
			if err != nil {
				return
			}
			_ = c.Close()
		}
	}()
	var once sync.Once
	release = func() {
		once.Do(func() {
			_ = l.Close()
			<-done
		})
	}
	t.Cleanup(release)
	return release
}

// Serial: frees and immediately rebinds a loopback port on every iteration.
func TestHoldPortReleasesSocketBeforeReturn(t *testing.T) {
	port := bustest.FreePorts(t, 1)[0]
	addr := fmt.Sprintf(loopbackAddrFmt, port)
	for i := range holdPortReleaseIterations {
		release := holdPort(t, port)
		// Dial once and wait for the held listener to close the connection so
		// the accept goroutine is running and re-entering Accept when release
		// closes the listener.
		c, err := net.DialTimeout(loopbackNetwork, addr, holdPortDialTimeout)
		if err != nil {
			t.Fatalf("iteration %d: dial held port %s: %v", i, addr, err)
		}
		_ = c.SetReadDeadline(time.Now().Add(holdPortDialTimeout))
		if _, err := io.Copy(io.Discard, c); err != nil {
			_ = c.Close()
			t.Fatalf("iteration %d: read held port %s: %v", i, addr, err)
		}
		_ = c.Close()

		release()
		l, err := net.Listen(loopbackNetwork, addr)
		if err != nil {
			t.Fatalf("iteration %d: listen %s immediately after release: %v", i, addr, err)
		}
		if err := l.Close(); err != nil {
			t.Fatalf("iteration %d: close %s: %v", i, addr, err)
		}
	}
}

func serverPort(s *natsserver.Server) int {
	return s.Addr().(*net.TCPAddr).Port
}

func clientURL(s *natsserver.Server) string {
	return fmt.Sprintf("nats://%s", s.Addr().String())
}

// streamMsgCount returns how many messages a stream holds.
func streamMsgCount(t *testing.T, url, stream string) uint64 {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("jetstream: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	st, err := js.Stream(ctx, stream)
	if err != nil {
		t.Fatalf("stream %s: %v", stream, err)
	}
	info, err := st.Info(ctx)
	if err != nil {
		t.Fatalf("stream info: %v", err)
	}
	return info.State.Msgs
}
