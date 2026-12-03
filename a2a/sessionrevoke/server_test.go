package sessionrevoke

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

func get(t *testing.T, h http.Handler, method, target string) (int, checkAnswer) {
	t.Helper()
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, httptest.NewRequest(method, target, nil))
	var a checkAnswer
	if err := json.Unmarshal(rr.Body.Bytes(), &a); err != nil {
		t.Fatalf("%s %s: body %q: %v", method, target, rr.Body.String(), err)
	}
	return rr.Code, a
}

// The handler: 200 ok only for a credential the set passes; 403 with a
// reason for one it refuses; 400 for a malformed query; 405 off GET; and
// /healthz by the subscription.
func TestHandler(t *testing.T) {
	c := newClock()
	s := NewSet(time.Hour, c.now)
	h := Handler(s)
	iat := c.now().Unix()

	if code, a := get(t, h, http.MethodGet, "/healthz"); code != http.StatusServiceUnavailable || a.OK {
		t.Fatalf("healthz before the subscription: %d %+v", code, a)
	}
	if code, a := get(t, h, http.MethodGet, fmt.Sprintf("/check?jti=j&iat=%d", iat)); code != http.StatusForbidden || a.OK || a.Reason == "" {
		t.Fatalf("check before the subscription: %d %+v", code, a)
	}

	s.Confirm(s.Epoch())
	c.advance(taskcred.Skew + time.Second)
	iat = c.now().Unix()
	if code, a := get(t, h, http.MethodGet, "/healthz"); code != http.StatusOK || !a.OK {
		t.Fatalf("healthz subscribed: %d %+v", code, a)
	}
	if code, a := get(t, h, http.MethodGet, fmt.Sprintf("/check?jti=j&iat=%d", iat)); code != http.StatusOK || !a.OK {
		t.Fatalf("check of a live credential: %d %+v", code, a)
	}
	if err := s.Add(lib.SessionTurnEnd{JTI: "j", Exp: c.now().Add(time.Minute).Unix()}); err != nil {
		t.Fatal(err)
	}
	if code, a := get(t, h, http.MethodGet, fmt.Sprintf("/check?jti=j&iat=%d", iat)); code != http.StatusForbidden || a.OK || a.Reason == "" {
		t.Fatalf("check of an ended credential: %d %+v", code, a)
	}
	for _, q := range []string{"/check", "/check?jti=j", "/check?iat=5", "/check?jti=j&iat=x", "/check?jti=j&iat=-1"} {
		if code, a := get(t, h, http.MethodGet, q); code != http.StatusBadRequest || a.OK {
			t.Errorf("%s: %d %+v", q, code, a)
		}
	}
	if code, a := get(t, h, http.MethodPost, fmt.Sprintf("/check?jti=k&iat=%d", iat)); code != http.StatusMethodNotAllowed || a.OK {
		t.Errorf("POST: %d %+v", code, a)
	}
}

// The socket is created 0600, replacing a stale one, and refuses to replace
// anything that is not a socket.
func TestListenSocketIsOwnerOnly(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "r.sock")
	l, err := ListenSocket(path)
	if err != nil {
		t.Fatal(err)
	}
	fi, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if fi.Mode()&os.ModeSocket == 0 || fi.Mode().Perm() != 0o600 {
		t.Fatalf("socket mode %s, want a 0600 socket", fi.Mode())
	}
	_ = l.Close()
	// A stale socket left by a crash: listen again over it.
	if _, err := os.Lstat(path); err != nil {
		// net.UnixListener.Close unlinks; leave one behind to replace.
		ln, err := net.Listen("unix", path)
		if err != nil {
			t.Fatal(err)
		}
		ln.(*net.UnixListener).SetUnlinkOnClose(false)
		_ = ln.Close()
	}
	l, err = ListenSocket(path)
	if err != nil {
		t.Fatalf("over a stale socket: %v", err)
	}
	_ = l.Close()

	plain := filepath.Join(dir, "plain")
	if err := os.WriteFile(plain, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := ListenSocket(plain); err == nil {
		t.Fatal("a regular file was replaced")
	}
}

// startServer runs an in-process NATS server on port (-1 for any).
func startServer(t *testing.T, port int) *server.Server {
	t.Helper()
	s, err := server.NewServer(&server.Options{Host: "127.0.0.1", Port: port, NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	return s
}

// socketClient is an HTTP client over the unix socket at path.
func socketClient(path string) *http.Client {
	return &http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			var d net.Dialer
			return d.DialContext(ctx, "unix", path)
		},
	}}
}

func check(t *testing.T, cl *http.Client, jti string, iat int64) (int, checkAnswer) {
	t.Helper()
	resp, err := cl.Get(fmt.Sprintf("http://unix/check?jti=%s&iat=%d", jti, iat))
	if err != nil {
		return 0, checkAnswer{}
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	var a checkAnswer
	_ = json.Unmarshal(body, &a)
	return resp.StatusCode, a
}

func waitUntil(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(15 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

// End to end on a real server: refused until subscribed; a published turn
// end refuses its jti; a server restart refuses everything while down and,
// once resubscribed, every credential issued before that.
func TestRunSubscribesAndAnswersOnTheSocket(t *testing.T) {
	srv := startServer(t, -1)
	port := srv.Addr().(*net.TCPAddr).Port
	url := srv.ClientURL()
	sock := filepath.Join(t.TempDir(), "r.sock")

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- Run(ctx, Config{
			URL: url, Socket: sock, MaxLifetime: time.Hour,
			NATSOptions: []nats.Option{nats.ReconnectWait(50 * time.Millisecond), nats.ReconnectJitter(0, 0)},
			Log:         slog.New(slog.NewTextHandler(io.Discard, nil)),
		})
	}()
	t.Cleanup(func() {
		cancel()
		<-done
	})
	cl := socketClient(sock)
	before := time.Now().Add(-time.Second).Unix()

	// Subscribed: a credential issued after the confirmation passes, one
	// from before it does not.
	var issued int64
	waitUntil(t, "the subscription confirmed", func() bool {
		// The next whole second past the skew: after the confirmation, and
		// clear of the skew the check allows for the gateway's clock.
		issued = time.Now().Add(taskcred.Skew).Unix() + 1
		code, _ := check(t, cl, "probe", issued)
		return code == http.StatusOK
	})
	if code, a := check(t, cl, "early", before); code != http.StatusForbidden || a.OK {
		t.Fatalf("a credential from before the subscription: %d %+v", code, a)
	}

	pub, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer pub.Close()
	body, _ := json.Marshal(lib.SessionTurnEnd{JTI: "ended", Exp: time.Now().Add(time.Minute).Unix()})
	if err := pub.Publish(lib.SessionTurnEndSubject, body); err != nil {
		t.Fatal(err)
	}
	waitUntil(t, "the turn end applied", func() bool {
		code, a := check(t, cl, "ended", issued)
		return code == http.StatusForbidden && !a.OK
	})
	if code, _ := check(t, cl, "other", issued); code != http.StatusOK {
		t.Fatalf("another credential: %d", code)
	}

	// The server goes away: everything is refused.
	srv.Shutdown()
	srv.WaitForShutdown()
	waitUntil(t, "refused while disconnected", func() bool {
		code, _ := check(t, cl, "other", issued)
		return code == http.StatusForbidden
	})

	// Back on the same port: resubscribed, the credential issued before the
	// restart stays refused, and a fresh one passes.
	time.Sleep(1100 * time.Millisecond) // so "fresh" is a later second than "issued"
	srv2 := startServer(t, port)
	t.Cleanup(srv2.Shutdown)
	var fresh int64
	waitUntil(t, "resubscribed", func() bool {
		fresh = time.Now().Add(taskcred.Skew).Unix() + 1
		code, _ := check(t, cl, "fresh", fresh)
		return code == http.StatusOK
	})
	if code, a := check(t, cl, "other", issued); code != http.StatusForbidden || a.OK {
		t.Fatalf("a credential issued before the reconnect: %d %+v", code, a)
	}
}
