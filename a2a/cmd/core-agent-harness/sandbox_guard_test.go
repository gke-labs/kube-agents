package main

import (
	"context"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/toolgrant"
	"github.com/go-steer/core-agent/v3/pkg/permissions"
)

// workerDockerfile is the one image the session and profile workers run
// this harness in.
const workerDockerfile = "../../Dockerfile.worker"

// bwrapInstall matches bubblewrap anywhere in a Dockerfile, by its package
// name or its binary's.
var bwrapInstall = regexp.MustCompile(`(?i)\b(bubblewrap|bwrap)\b`)

// dockerfileShipsBwrap says whether the Dockerfile at path names bubblewrap
// outside its comment lines.
func dockerfileShipsBwrap(t *testing.T, path string) bool {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read %s: %v", path, err)
	}
	for _, line := range strings.Split(string(b), "\n") {
		if strings.HasPrefix(strings.TrimSpace(line), "#") {
			continue
		}
		if bwrapInstall.MatchString(line) {
			return true
		}
	}
	return false
}

// TestTheWorkerImageShipsNoBwrap: core-agent 3.3.1's default "auto" sandbox
// wraps every bash call in bwrap when bwrap is on PATH and its namespace
// probe passes, and falls back to a plain shell when it isn't. The harness
// leaves the sandbox at auto (mode "off" would also drop the gate's
// write-target check), so the worker image not shipping bwrap is what keeps
// bash behaving as it does. Adopting core-agent's OS sandbox in worker pods
// changes what a bash call can write and read (a fresh /tmp per call,
// masked credential dirs); it is an F10 decision on the gap list, not
// something an image change should do by the way.
func TestTheWorkerImageShipsNoBwrap(t *testing.T) {
	if dockerfileShipsBwrap(t, workerDockerfile) {
		t.Fatalf("%s installs bubblewrap: core-agent's auto sandbox would start wrapping every bash call in the worker. Adopting the OS sandbox in worker pods is a deliberate F10 decision (gap list); make it there, with the harness's sandbox options set explicitly, not through the image", workerDockerfile)
	}
}

// TestTheBwrapGuardSeesAnInstallAndSkipsComments: the guard's match, on
// copies of the worker Dockerfile: an install line naming bubblewrap is
// caught, and a comment naming it isn't.
func TestTheBwrapGuardSeesAnInstallAndSkipsComments(t *testing.T) {
	b, err := os.ReadFile(workerDockerfile)
	if err != nil {
		t.Fatal(err)
	}
	for name, c := range map[string]struct {
		extra string
		want  bool
	}{
		"an install line": {"RUN apt-get update && apt-get install -y bubblewrap\n", true},
		"the binary":      {"COPY --from=tools /usr/bin/bwrap /usr/bin/bwrap\n", true},
		"a comment":       {"# no bwrap here: see the sandbox guard test\n", false},
	} {
		path := filepath.Join(t.TempDir(), "Dockerfile.worker")
		if err := os.WriteFile(path, append(append([]byte{}, b...), c.extra...), 0o600); err != nil {
			t.Fatal(err)
		}
		if got := dockerfileShipsBwrap(t, path); got != c.want {
			t.Errorf("%s: guard says %v, want %v", name, got, c.want)
		}
	}
}

// TestBashRunsUnwrappedWithoutBwrapOnPath: with no bwrap on PATH, as in a
// worker pod, the persona shell's gate runs a bash command as a plain
// /bin/sh -c, so CI, the pod and a machine that has bwrap exercise the same
// path.
func TestBashRunsUnwrappedWithoutBwrapOnPath(t *testing.T) {
	t.Setenv("PATH", t.TempDir())
	g, err := toolgrant.Policy{Shell: true}.CoreAgent("/scratch")
	if err != nil {
		t.Fatal(err)
	}
	_, opts, _, err := policySetup(coreagentwire.Policy{Tools: g.Builtins, Allow: g.Allow, Deny: g.Deny, AnyShellCommand: g.AnyShellCommand}, nil, "/scratch")
	if err != nil {
		t.Fatal(err)
	}
	if opts.Mode != permissions.ModeYolo {
		t.Fatalf("the persona shell gate runs in mode %v, want yolo", opts.Mode)
	}
	bin, args, err := permissions.New(opts).WrapBashCommand(context.Background(), "echo hi", "/scratch")
	if err != nil {
		t.Fatal(err)
	}
	if bin != "/bin/sh" || !slices.Equal(args, []string{"-c", "echo hi"}) {
		t.Errorf("WrapBashCommand = %q %q, want /bin/sh -c \"echo hi\" (unwrapped)", bin, args)
	}
}
