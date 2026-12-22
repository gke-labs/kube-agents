package main

import (
	"os"
	"path/filepath"
	"regexp"
	"testing"
)

// workerDockerfile is the one image the session and profile workers run
// this harness in.
const workerDockerfile = "../../Dockerfile.worker"

// bwrapInstall matches bubblewrap anywhere in a Dockerfile, by its package
// name or its binary's.
var bwrapInstall = regexp.MustCompile(`(?i)\b(bubblewrap|bwrap)\b`)

// dockerfileShipsBwrap says whether the Dockerfile at path names bubblewrap.
func dockerfileShipsBwrap(t *testing.T, path string) bool {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read %s: %v", path, err)
	}
	return bwrapInstall.Match(b)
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

// TestTheBwrapGuardSeesAnInstall: the guard's match, on a copy of the worker
// Dockerfile with bubblewrap added to its apt line.
func TestTheBwrapGuardSeesAnInstall(t *testing.T) {
	b, err := os.ReadFile(workerDockerfile)
	if err != nil {
		t.Fatal(err)
	}
	added := regexp.MustCompile(`apt-get install -y --no-install-recommends `).ReplaceAll(b, []byte("apt-get install -y --no-install-recommends bubblewrap "))
	if string(added) == string(b) {
		t.Fatal("the worker Dockerfile has no apt-get install line to add bubblewrap to")
	}
	path := filepath.Join(t.TempDir(), "Dockerfile.worker")
	if err := os.WriteFile(path, added, 0o600); err != nil {
		t.Fatal(err)
	}
	if !dockerfileShipsBwrap(t, path) {
		t.Fatal("the guard missed bubblewrap on the apt line")
	}
}
