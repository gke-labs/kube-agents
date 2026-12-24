package envtestguard

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"sigs.k8s.io/controller-runtime/pkg/envtest"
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

// A caller-set server Path survives a second Wrap: the first records it and
// the second keeps that record rather than falling back to envtest's lookup.
func TestASecondWrapKeepsACallerSetPath(t *testing.T) {
	t.Setenv("KUBEBUILDER_ASSETS", "/assets")
	t.Setenv(EtcdEnvVar, "")
	t.Setenv(APIServerEnvVar, "")
	env := &envtest.Environment{}
	env.ControlPlane.Etcd = &envtest.Etcd{Path: "/custom/etcd"}
	env.ControlPlane.GetAPIServer().Path = "/custom/kube-apiserver"
	Wrap(env)
	Wrap(env)
	if got := os.Getenv(EtcdEnvVar); got != "/custom/etcd" {
		t.Errorf("after a second Wrap, %s = %q, want the caller's /custom/etcd", EtcdEnvVar, got)
	}
	if got := os.Getenv(APIServerEnvVar); got != "/custom/kube-apiserver" {
		t.Errorf("after a second Wrap, %s = %q, want the caller's /custom/kube-apiserver", APIServerEnvVar, got)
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

// The a2a module keeps its own copy of this package; the two must not drift.
func TestTheA2ACopyIsIdentical(t *testing.T) {
	for _, name := range []string{"guard.go", "arm_linux.go", "arm_other.go", "alive_unix.go", "alive_other.go"} {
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

// The shim starts a server only while the process Wrap recorded is still its
// parent.
func TestParentAliveWantsTheRecordedParent(t *testing.T) {
	if err := parentAlive("4242", 4242); err != nil {
		t.Errorf("the recorded parent: %v", err)
	}
	for name, tc := range map[string]struct {
		want string
		got  int
	}{
		"reparented to pid 1":                 {"4242", 1},
		"reparented to a sub-reaper":          {"4242", 777},
		"no recorded parent":                  {"", 4242},
		"a recorded parent that is not a pid": {"x", 4242},
	} {
		if err := parentAlive(tc.want, tc.got); err == nil {
			t.Errorf("%s: no error", name)
		}
	}
}

// Wrap records this process as the servers' parent.
func TestWrapRecordsThisProcessAsTheParent(t *testing.T) {
	t.Setenv(ParentEnvVar, "")
	t.Setenv("KUBEBUILDER_ASSETS", "/assets")
	Wrap(&envtest.Environment{})
	if got, want := os.Getenv(ParentEnvVar), strconv.Itoa(os.Getpid()); got != want {
		t.Errorf("%s = %q, want this process %q", ParentEnvVar, got, want)
	}
}

// A links directory is removed once its process has ended, and kept while
// it runs or when its name is not one of ours.
func TestPruneLinksRemovesOnlyEndedProcessesDirectories(t *testing.T) {
	tmp := t.TempDir()
	dead := exec.Command("true")
	if err := dead.Run(); err != nil {
		t.Fatal(err)
	}
	mk := func(name string) string {
		p := filepath.Join(tmp, name)
		if err := os.Mkdir(p, 0o755); err != nil {
			t.Fatal(err)
		}
		return p
	}
	ended := mk(linksPrefix + strconv.Itoa(dead.ProcessState.Pid()) + "-abc")
	live := mk(linksPrefix + strconv.Itoa(os.Getpid()) + "-abc")
	other := mk("envtestguard-notapid")
	pruneLinks(tmp)
	if _, err := os.Stat(ended); !os.IsNotExist(err) {
		t.Errorf("the ended process's directory is still there: %v", err)
	}
	for _, p := range []string{live, other} {
		if _, err := os.Stat(p); err != nil {
			t.Errorf("%s was removed: %v", p, err)
		}
	}
}
