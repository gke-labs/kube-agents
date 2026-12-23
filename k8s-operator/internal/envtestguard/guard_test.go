package envtestguard

import (
	"bufio"
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"sigs.k8s.io/controller-runtime/pkg/envtest"
)

const (
	// helperEnvVar turns TestHelperHoldsAnEnvtest on in a child run; its
	// value is the run's marker, which the servers inherit and the parent
	// finds them by.
	helperEnvVar = "ENVTESTGUARD_TEST_HELPER_MARKER"
	// helperUnguardedEnvVar makes the helper skip Wrap, to show what the
	// guard prevents.
	helperUnguardedEnvVar = "ENVTESTGUARD_TEST_HELPER_UNGUARDED"
	helperUpLine          = "ENVTESTGUARD_SERVERS_UP"
)

// shimAs runs this test binary under name with env added, as envtest would
// start a redirected server.
func shimAs(t *testing.T, name string, env ...string) (int, string) {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(t.TempDir(), name)
	if err := os.Symlink(exe, link); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(link, "-test.run=^$")
	cmd.Env = append(os.Environ(), env...)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	err = cmd.Run()
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		return exit.ExitCode(), stderr.String()
	}
	if err != nil {
		t.Fatal(err)
	}
	return 0, stderr.String()
}

// With its variable set to a binary that cannot run, the shim fails loudly
// rather than falling through to the test binary.
func TestTheShimRefusesAServerItCannotRun(t *testing.T) {
	notExec := filepath.Join(t.TempDir(), "etcd")
	if err := os.WriteFile(notExec, []byte("#!/bin/sh\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	for name, tc := range map[string]struct{ server, key, real string }{
		"a missing etcd":                       {etcdName, EtcdEnvVar, "/nonexistent/etcd"},
		"a non-executable etcd":                {etcdName, EtcdEnvVar, notExec},
		"a kube-apiserver that is a directory": {apiServerName, APIServerEnvVar, t.TempDir()},
	} {
		code, stderr := shimAs(t, tc.server, tc.key+"="+tc.real)
		if code != shimFailed || !strings.Contains(stderr, "cannot be run") || !strings.Contains(stderr, tc.key) {
			t.Errorf("%s: exit %d, stderr %q; want exit %d naming %s", name, code, stderr, shimFailed, tc.key)
		}
	}
}

// Without its variable, a binary that happens to be named etcd is just the
// test binary.
func TestTheShimStepsAsideWithoutItsVariable(t *testing.T) {
	if code, stderr := shimAs(t, etcdName, EtcdEnvVar+"="); code != 0 {
		t.Errorf("exit %d, stderr %q; want the test binary's own exit 0", code, stderr)
	}
}

// Wrap resolves the real servers as envtest would and points the
// Environment at the shim's links.
func TestWrapRedirectsBothServersToTheShim(t *testing.T) {
	t.Setenv("KUBEBUILDER_ASSETS", "/assets")
	t.Setenv("TEST_ASSET_ETCD", "/override/etcd")
	t.Setenv(EtcdEnvVar, "")
	t.Setenv(APIServerEnvVar, "")
	env := &envtest.Environment{}
	Wrap(env)
	if got := os.Getenv(EtcdEnvVar); got != "/override/etcd" {
		t.Errorf("%s = %q, want the TEST_ASSET_ETCD override", EtcdEnvVar, got)
	}
	if got := os.Getenv(APIServerEnvVar); got != "/assets/kube-apiserver" {
		t.Errorf("%s = %q, want KUBEBUILDER_ASSETS/kube-apiserver", APIServerEnvVar, got)
	}
	exe, _ := os.Executable()
	for name, path := range map[string]string{etcdName: env.ControlPlane.Etcd.Path, apiServerName: env.ControlPlane.GetAPIServer().Path} {
		if filepath.Base(path) != name {
			t.Errorf("%s path %q is not the shim's %s link", name, path, name)
		}
		if target, err := filepath.EvalSymlinks(path); err != nil || target != mustEval(t, exe) {
			t.Errorf("%s link %q resolves to %q (%v), want this test binary", name, path, target, err)
		}
	}
	// A second Wrap of the same Environment keeps the real paths.
	Wrap(env)
	if got := os.Getenv(EtcdEnvVar); got != "/override/etcd" {
		t.Errorf("after a second Wrap, %s = %q", EtcdEnvVar, got)
	}
}

func mustEval(t *testing.T, p string) string {
	t.Helper()
	r, err := filepath.EvalSymlinks(p)
	if err != nil {
		t.Fatal(err)
	}
	return r
}

// TestHelperHoldsAnEnvtest is the child run of the tests below: it starts a
// guarded envtest, says so, and blocks until it is killed or times out.
func TestHelperHoldsAnEnvtest(t *testing.T) {
	if os.Getenv(helperEnvVar) == "" {
		t.Skip("child-run helper")
	}
	env := &envtest.Environment{}
	if os.Getenv(helperUnguardedEnvVar) == "" {
		Wrap(env)
	}
	if _, err := env.Start(); err != nil {
		t.Fatalf("envtest start: %v", err)
	}
	fmt.Println(helperUpLine)
	select {}
}

// serversOf lists the etcd and kube-apiserver processes whose environment
// carries marker.
func serversOf(marker string) []int {
	var pids []int
	entries, _ := os.ReadDir("/proc")
	for _, e := range entries {
		pid, err := strconv.Atoi(e.Name())
		if err != nil {
			continue
		}
		comm, err := os.ReadFile(filepath.Join("/proc", e.Name(), "comm"))
		if err != nil {
			continue
		}
		if c := strings.TrimSpace(string(comm)); c != etcdName && c != apiServerName {
			continue
		}
		environ, err := os.ReadFile(filepath.Join("/proc", e.Name(), "environ"))
		if err != nil {
			continue
		}
		if bytes.Contains(environ, []byte(helperEnvVar+"="+marker+"\x00")) {
			pids = append(pids, pid)
		}
	}
	return pids
}

// When the test process dies without stopping its envtest (killed, or ended
// by go test's -timeout alarm), the guarded servers die with it.
func TestTheServersDieWithTheTestProcess(t *testing.T) {
	assets := os.Getenv("KUBEBUILDER_ASSETS")
	if assets == "" {
		t.Skip("KUBEBUILDER_ASSETS unset: no envtest binaries")
	}
	if _, err := os.Stat(filepath.Join(assets, apiServerName)); err != nil {
		t.Skipf("no kube-apiserver in KUBEBUILDER_ASSETS: %v", err)
	}
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	for _, mode := range []string{"killed", "timed out"} {
		t.Run(mode, func(t *testing.T) {
			marker := randomMarker(t)
			args := []string{"-test.run=^TestHelperHoldsAnEnvtest$"}
			if mode == "timed out" {
				args = append(args, "-test.timeout=60s")
			}
			cmd := exec.Command(exe, args...)
			cmd.Env = append(os.Environ(), helperEnvVar+"="+marker)
			out, err := cmd.StdoutPipe()
			if err != nil {
				t.Fatal(err)
			}
			if err := cmd.Start(); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() {
				// Whatever the outcome, leave no server of this run behind.
				for _, pid := range serversOf(marker) {
					_ = syscall.Kill(pid, syscall.SIGKILL)
				}
			})
			up := make(chan bool, 1)
			go func() {
				s := bufio.NewScanner(out)
				for s.Scan() {
					if strings.Contains(s.Text(), helperUpLine) {
						up <- true
					}
				}
				close(up)
			}()
			select {
			case ok := <-up:
				if !ok {
					_ = cmd.Wait()
					t.Fatalf("the child ended before its envtest came up")
				}
			case <-time.After(90 * time.Second):
				_ = cmd.Process.Kill()
				t.Fatalf("the child's envtest did not come up in 90s")
			}
			if n := len(serversOf(marker)); n != 2 {
				t.Fatalf("found %d servers carrying the run's marker while it ran, want etcd and kube-apiserver", n)
			}
			if mode == "killed" {
				_ = cmd.Process.Kill()
			}
			done := make(chan struct{})
			go func() { _ = cmd.Wait(); close(done) }()
			select {
			case <-done:
			case <-time.After(120 * time.Second):
				_ = cmd.Process.Kill()
				t.Fatalf("the child outlived its -test.timeout")
			}
			deadline := time.Now().Add(15 * time.Second)
			for {
				left := serversOf(marker)
				if len(left) == 0 {
					return
				}
				if time.Now().After(deadline) {
					t.Fatalf("%s: %d servers outlived the test process 15s later (pids %v)", mode, len(left), left)
				}
				time.Sleep(200 * time.Millisecond)
			}
		})
	}
}

func randomMarker(t *testing.T) string {
	t.Helper()
	b := make([]byte, 8)
	if _, err := rand.Read(b); err != nil {
		t.Fatal(err)
	}
	return hex.EncodeToString(b)
}

// The a2a module keeps its own copy of this package; the two must not drift.
func TestTheA2ACopyIsIdentical(t *testing.T) {
	for _, name := range []string{"guard.go", "arm_linux.go", "arm_other.go"} {
		ours, err := os.ReadFile(name)
		if err != nil {
			t.Fatal(err)
		}
		theirs, err := os.ReadFile(filepath.Join("..", "..", "..", "a2a", "internal", "envtestguard", name))
		if err != nil {
			t.Fatalf("a2a copy of %s: %v", name, err)
		}
		if !bytes.Equal(ours, theirs) {
			t.Errorf("a2a/internal/envtestguard/%s differs from k8s-operator/internal/envtestguard/%s; keep them identical", name, name)
		}
	}
}
