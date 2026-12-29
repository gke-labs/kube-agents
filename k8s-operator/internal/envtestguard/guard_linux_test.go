//go:build linux

package envtestguard

import (
	"bufio"
	"bytes"
	"crypto/rand"
	"encoding/hex"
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

// These tests read /proc and depend on the parent-death signal, so they run
// on Linux only.

const (
	// helperEnvVar turns TestHelperHoldsAnEnvtest on in a child run; its
	// value is the run's marker, which the servers inherit and the parent
	// finds them by.
	helperEnvVar = "ENVTESTGUARD_TEST_HELPER_MARKER"
	// helperUnguardedEnvVar makes the helper skip Wrap, to show what the
	// guard prevents.
	helperUnguardedEnvVar = "ENVTESTGUARD_TEST_HELPER_UNGUARDED"
	helperUpLine          = "ENVTESTGUARD_SERVERS_UP"
	// helperTimeout ends the "timed out" child by go test's alarm: well past
	// an envtest start under load, short enough to keep the test quick.
	helperTimeout = "30s"
)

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
			// The killed child gets a ceiling too, so it cannot outlive a
			// test that stops waiting for it.
			timeout := "120s"
			if mode == "timed out" {
				timeout = helperTimeout
			}
			args := []string{"-test.run=^TestHelperHoldsAnEnvtest$", "-test.timeout=" + timeout}
			cmd := exec.Command(exe, args...)
			cmd.Env = append(os.Environ(), helperEnvVar+"="+marker)
			// If this test itself is killed, the child and its servers
			// go with it.
			cmd.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGKILL}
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
