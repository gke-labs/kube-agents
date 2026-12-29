package authcallout

import (
	"io"
	"net"
	"net/url"
	"os"
	"strings"
	"testing"

	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/envtest"

	"github.com/gke-labs/kube-agents/a2a/internal/envtestguard"
)

// How the envtest suite starts its API server, and why it does not call
// envtest's Start once and stop there.
//
// envtest picks the etcd client port and the API server port by binding port 0,
// closing the listener, and handing the number to the child process. Its port
// cache keeps two envtest users off the same number; it does not keep anyone
// else off it. The tests in this package that start a control plane run in
// parallel with each other, some of them beside a NATS server and an HTTP
// server on port 0, and `go test ./...` runs other packages' listeners beside
// them, so a number can be taken between the close and the child's bind. etcd then exits
// with "bind: address already in use".
//
// envtest retries that five times, but keeps the URL it chose on the first try,
// so all five hit the same taken port and fail in a fraction of a second. The
// error it returns says "timeout waiting for process etcd to start
// successfully" and says nothing of the port, because the child's stderr is
// discarded. A new Environment is the only way to get a new port, so that is
// what a failed start retries with here, and etcd's stderr is kept so that a
// start that fails every time says why.

const (
	// envtestStartAttempts is how many Environments one test may try. Each
	// failed one has already been through envtest's own five tries on one
	// port; three independent draws from the ephemeral range all landing on a
	// port taken in the same few milliseconds is not a flake worth a fourth.
	envtestStartAttempts = 3
	// etcdStderrTailBytes bounds what a failed start prints of etcd's stderr.
	// The fatal line that names the cause is the last one etcd writes; its
	// stack trace makes it about 600 bytes.
	etcdStderrTailBytes = 2048
	// loopbackAnyPort asks the kernel for a free loopback port, for the test
	// that takes one before etcd can.
	loopbackAnyPort = "127.0.0.1:0"
	// etcdClientScheme is the scheme envtest gives the etcd client URL.
	etcdClientScheme = "http"
	// attachOutputEnv is envtest's switch for copying the control plane's
	// output to the test's own, and attachOutputOn the value that turns it on.
	attachOutputEnv = "KUBEBUILDER_ATTACH_CONTROL_PLANE_OUTPUT"
	attachOutputOn  = "true"
)

// keepEtcdStderr points etcd's stderr at buf. envtest attaches the test's own
// stderr only when no writer is set, so with its switch on this keeps both.
func keepEtcdStderr(etcd *envtest.Etcd, buf *lockedBuffer) {
	if os.Getenv(attachOutputEnv) == attachOutputOn {
		etcd.Err = io.MultiWriter(os.Stderr, buf)
		return
	}
	etcd.Err = buf
}

// stopFailedEnvtest stops what a failed start left running and removes etcd's
// data directory. envtest removes that directory only for the try that made
// it, and a start that failed has been through more than one try, so Stop
// alone leaves it in the temp directory. A directory the caller chose stays.
func stopFailedEnvtest(env *envtest.Environment, callerDataDir string) {
	_ = env.Stop()
	if dir := env.ControlPlane.Etcd.DataDir; dir != "" && dir != callerDataDir {
		_ = os.RemoveAll(dir)
	}
}

// stderrTail is the last n bytes a child process wrote to stderr. The buffer
// is pool_test.go's locked one because os/exec writes from its own goroutine,
// and a child that is slow to die may still be writing.
func stderrTail(b *lockedBuffer, n int) string {
	s := b.String()
	if len(s) > n {
		s = s[len(s)-n:]
	}
	return s
}

// startEnvtest starts a real API server for t and stops it when t ends. It
// skips t when the envtest binaries are not installed.
func startEnvtest(t *testing.T) *rest.Config {
	t.Helper()
	if os.Getenv("KUBEBUILDER_ASSETS") == "" {
		t.Skip("KUBEBUILDER_ASSETS is unset; install the envtest binaries with " +
			"`make -C ../k8s-operator setup-envtest` from a2a/, then set it from " +
			"`make -C ../k8s-operator -s envtest-path`")
	}
	return startEnvtestFrom(t, func(int) *envtest.Environment { return &envtest.Environment{} })
}

// startEnvtestFrom is startEnvtest with the Environment for each attempt
// supplied by the caller, so a test can hand the first attempt a port that is
// already taken.
func startEnvtestFrom(t *testing.T, newEnv func(attempt int) *envtest.Environment) *rest.Config {
	t.Helper()
	var lastErr error
	var lastStderr string
	for attempt := range envtestStartAttempts {
		env := newEnv(attempt)
		envtestguard.Wrap(env)
		if env.ControlPlane.Etcd == nil {
			env.ControlPlane.Etcd = &envtest.Etcd{}
		}
		etcdStderr := &lockedBuffer{}
		keepEtcdStderr(env.ControlPlane.Etcd, etcdStderr)
		callerDataDir := env.ControlPlane.Etcd.DataDir

		cfg, err := env.Start()
		if err == nil {
			t.Cleanup(func() { _ = env.Stop() })
			return cfg
		}
		stopFailedEnvtest(env, callerDataDir)
		lastErr, lastStderr = err, stderrTail(etcdStderr, etcdStderrTailBytes)
		t.Logf("starting the API server, attempt %d of %d: %v\netcd stderr, last %d bytes:\n%s",
			attempt+1, envtestStartAttempts, err, etcdStderrTailBytes, lastStderr)
	}
	t.Fatalf("starting the API server: %d attempts, each on new ports, all failed; the last: %v\netcd stderr, last %d bytes:\n%s",
		envtestStartAttempts, lastErr, etcdStderrTailBytes, lastStderr)
	return nil
}

// The failure the pool runner showed, made on purpose: the port envtest chose
// for etcd is taken before etcd binds it. envtest's own retries cannot recover,
// because they reuse the port; the start has to come back on a second
// Environment.
func TestLiveAnEnvtestStartSurvivesATakenEtcdPort(t *testing.T) {
	t.Parallel()
	if os.Getenv("KUBEBUILDER_ASSETS") == "" {
		t.Skip("KUBEBUILDER_ASSETS is unset; run with the envtest binaries (make -C k8s-operator setup-envtest)")
	}
	taken, err := net.Listen("tcp", loopbackAnyPort)
	if err != nil {
		t.Fatalf("taking a port: %v", err)
	}
	t.Cleanup(func() { _ = taken.Close() })

	// Control: on the taken port alone, envtest fails, and etcd's stderr
	// names the port. Without this the test below could pass because the
	// port was never in etcd's way.
	blocked := &envtest.Environment{}
	blockedStderr := &lockedBuffer{}
	blocked.ControlPlane.Etcd = &envtest.Etcd{
		URL: &url.URL{Scheme: etcdClientScheme, Host: taken.Addr().String()},
	}
	keepEtcdStderr(blocked.ControlPlane.Etcd, blockedStderr)
	envtestguard.Wrap(blocked)
	_, err = blocked.Start()
	blockedDataDir := blocked.ControlPlane.Etcd.DataDir
	stopFailedEnvtest(blocked, "")
	if blockedDataDir == "" {
		t.Error("envtest recorded no etcd data directory for the failed start")
	} else if _, statErr := os.Stat(blockedDataDir); !os.IsNotExist(statErr) {
		t.Errorf("etcd's data directory %s is still there after the failed start was stopped (stat: %v)", blockedDataDir, statErr)
	}
	if err == nil {
		t.Fatal("envtest started etcd on a port that was already taken")
	}
	// The wording is controller-runtime's own, so it is logged, not asserted.
	t.Logf("envtest's error on a taken port: %v", err)
	if got := stderrTail(blockedStderr, etcdStderrTailBytes); !strings.Contains(got, "address already in use") {
		t.Errorf("etcd's stderr does not name the taken port:\n%s", got)
	}

	attempts := 0
	cfg := startEnvtestFrom(t, func(attempt int) *envtest.Environment {
		attempts++
		env := &envtest.Environment{}
		if attempt == 0 {
			env.ControlPlane.Etcd = &envtest.Etcd{
				URL: &url.URL{Scheme: etcdClientScheme, Host: taken.Addr().String()},
			}
		}
		return env
	})
	if cfg == nil {
		t.Fatal("no config from a start that did not fail the test")
	}
	// At least two: a later Environment may lose a port of its own to a
	// neighbour, which is the case the helper is there to take.
	if attempts < 2 {
		t.Errorf("start took %d Environments, want at least 2: one on the taken port, then a new port", attempts)
	}
}
