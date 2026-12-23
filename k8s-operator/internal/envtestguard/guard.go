// Package envtestguard ties envtest's etcd and kube-apiserver to the test
// process that starts them, so a run that never reaches Environment.Stop
// leaves nothing behind.
//
// envtest starts both servers as ordinary children in a process group of
// their own. When go test's -timeout alarm panics the test binary, or the
// binary is killed, Stop never runs and the servers are reparented to pid 1,
// where they keep their ports, memory and data directories until someone
// sweeps them by hand.
//
// Wrap points an Environment's etcd and kube-apiserver at this test binary,
// through symlinks named after each server. When the binary starts under one
// of those names with the matching environment variable set, this package's
// init asks the kernel for SIGKILL on the death of its parent
// (PR_SET_PDEATHSIG, Linux only) and then execs the real server, which keeps
// the request. envtest exposes no SysProcAttr of its own to carry it.
//
// The parent-death signal fires when the thread that started the child
// exits. Go retires a thread only when a goroutine locked to it with
// runtime.LockOSThread returns, so no Environment may be started from such a
// goroutine.
//
// The same file lives in k8s-operator/internal/envtestguard and
// a2a/internal/envtestguard, one per Go module; keep them identical.
package envtestguard

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"

	"sigs.k8s.io/controller-runtime/pkg/envtest"
)

const (
	// EtcdEnvVar and APIServerEnvVar hold the real servers' paths for the
	// shim. They are set in the test process by Wrap and inherited by the
	// servers it starts.
	EtcdEnvVar      = "KUBE_AGENTS_ENVTEST_GUARD_ETCD"
	APIServerEnvVar = "KUBE_AGENTS_ENVTEST_GUARD_KUBE_APISERVER"
	// ParentEnvVar holds the test process's pid, which the shim checks is
	// still its parent once the parent-death request is in place.
	ParentEnvVar = "KUBE_AGENTS_ENVTEST_GUARD_PARENT"

	etcdName      = "etcd"
	apiServerName = "kube-apiserver"
	// assetsDefaultPath is envtest's last resort for its binaries
	// (process.AssetsDefaultPath).
	assetsDefaultPath = "/usr/local/kubebuilder/bin"
	// shimFailed is the exit status when the shim cannot start the server.
	shimFailed = 127
	// linksPrefix starts the name of a links directory, followed by the
	// owning process's pid and a dash.
	linksPrefix = "envtestguard-"
)

var (
	linksOnce sync.Once
	linksDir  string
	linksErr  error
	// sanitize turns a binary name into envtest's TEST_ASSET_ suffix.
	sanitize = regexp.MustCompile("[^A-Z0-9]+")
)

func init() {
	shim(os.Args, os.Getenv, os.Stderr)
}

// shim execs the real server when this binary was started as one of the
// servers Wrap redirected; otherwise it returns and the test binary runs.
func shim(args []string, getenv func(string) string, stderr *os.File) {
	if len(args) == 0 {
		return
	}
	var key string
	switch filepath.Base(args[0]) {
	case etcdName:
		key = EtcdEnvVar
	case apiServerName:
		key = APIServerEnvVar
	default:
		return
	}
	real := getenv(key)
	if real == "" {
		return
	}
	if err := executable(real); err != nil {
		fmt.Fprintf(stderr, "envtestguard: %s names %q, which cannot be run: %v\n", key, real, err)
		os.Exit(shimFailed)
	}
	if err := armParentDeath(); err != nil {
		fmt.Fprintf(stderr, "envtestguard: %v\n", err)
		os.Exit(shimFailed)
	}
	if err := parentAlive(getenv(ParentEnvVar), os.Getppid()); err != nil {
		fmt.Fprintf(stderr, "envtestguard: %v\n", err)
		os.Exit(shimFailed)
	}
	env := make([]string, 0, len(os.Environ()))
	for _, kv := range os.Environ() {
		if !strings.HasPrefix(kv, EtcdEnvVar+"=") && !strings.HasPrefix(kv, APIServerEnvVar+"=") && !strings.HasPrefix(kv, ParentEnvVar+"=") {
			env = append(env, kv)
		}
	}
	err := syscall.Exec(real, append([]string{real}, args[1:]...), env) // #nosec G204 G702 -- test-only shim: real is the envtest server path the parent test process resolved and passed to its own child, checked to be an executable file above; args are envtest's own flags, exec'd without a shell
	fmt.Fprintf(stderr, "envtestguard: exec %q: %v\n", real, err)
	os.Exit(shimFailed)
}

// parentAlive checks, after the parent-death request is in place, that the
// process that started this server is still its parent: want is the pid Wrap
// recorded, got is getppid. A parent that died before the request landed has
// left this process with another parent (pid 1, or a sub-reaper), which the
// request will never fire for, so the server must not start.
func parentAlive(want string, got int) error {
	if want == "" {
		return fmt.Errorf("%s is unset, so the parent this server is tied to is unknown", ParentEnvVar)
	}
	pid, err := strconv.Atoi(want)
	if err != nil {
		return fmt.Errorf("%s=%q is not a pid", ParentEnvVar, want)
	}
	if got != pid {
		return fmt.Errorf("the test process %d that started this server is gone (parent now %d)", pid, got)
	}
	return nil
}

// executable reports why path is not a runnable regular file, or nil.
func executable(path string) error {
	fi, err := os.Stat(path)
	if err != nil {
		return err
	}
	if !fi.Mode().IsRegular() {
		return errors.New("not a regular file")
	}
	if fi.Mode().Perm()&0o111 == 0 {
		return errors.New("not executable")
	}
	return nil
}

// Wrap redirects env's etcd and kube-apiserver through the shim. Call it
// before env.Start. It leaves env alone when envtest is to download its
// binaries or use an existing cluster, and on any error making the links, so
// a run it cannot guard behaves as it did without it.
func Wrap(env *envtest.Environment) {
	if env.DownloadBinaryAssets || (env.UseExistingCluster != nil && *env.UseExistingCluster) {
		return
	}
	dir, err := links()
	if err != nil {
		return
	}
	if env.ControlPlane.Etcd == nil {
		env.ControlPlane.Etcd = &envtest.Etcd{}
	}
	api := env.ControlPlane.GetAPIServer()
	_ = os.Setenv(ParentEnvVar, strconv.Itoa(os.Getpid()))
	redirect(&env.ControlPlane.Etcd.Path, EtcdEnvVar, etcdName, env.BinaryAssetsDirectory, dir)
	redirect(&api.Path, APIServerEnvVar, apiServerName, env.BinaryAssetsDirectory, dir)
}

// redirect records the real binary for name, resolved as envtest would, and
// points path at the shim's link for it.
func redirect(path *string, key, name, assetDir, dir string) {
	real := *path
	if filepath.Dir(real) == dir {
		// Already wrapped: keep the real binary the first Wrap recorded.
		real = os.Getenv(key)
	}
	if real == "" {
		real = binPath(name, assetDir)
	}
	_ = os.Setenv(key, real)
	*path = filepath.Join(dir, name)
}

// binPath is envtest's process.BinPathFinder, which is internal.
func binPath(name, assetDir string) string {
	if v, ok := os.LookupEnv("TEST_ASSET_" + sanitize.ReplaceAllString(strings.ToUpper(name), "_")); ok {
		return v
	}
	if v, ok := os.LookupEnv("KUBEBUILDER_ASSETS"); ok {
		return filepath.Join(v, name)
	}
	if assetDir != "" {
		return filepath.Join(assetDir, name)
	}
	return filepath.Join(assetsDefaultPath, name)
}

// links makes, once per process, a directory under os.TempDir holding etcd
// and kube-apiserver symlinks to this binary. Its name carries this
// process's pid, and each new one removes those left by processes that have
// ended, so killed runs do not pile them up and nothing lands in the source
// tree.
func links() (string, error) {
	linksOnce.Do(func() {
		exe, err := os.Executable()
		if err != nil {
			linksErr = err
			return
		}
		pruneLinks(os.TempDir())
		dir, err := os.MkdirTemp("", linksPrefix+strconv.Itoa(os.Getpid())+"-")
		if err != nil {
			linksErr = err
			return
		}
		for _, name := range []string{etcdName, apiServerName} {
			if err := os.Symlink(exe, filepath.Join(dir, name)); err != nil {
				linksErr = err
				return
			}
		}
		linksDir = dir
	})
	return linksDir, linksErr
}

// pruneLinks removes links directories under tmp whose process has ended.
func pruneLinks(tmp string) {
	entries, err := os.ReadDir(tmp)
	if err != nil {
		return
	}
	for _, e := range entries {
		rest, ok := strings.CutPrefix(e.Name(), linksPrefix)
		if !ok || !e.IsDir() {
			continue
		}
		pidText, _, ok := strings.Cut(rest, "-")
		pid, err := strconv.Atoi(pidText)
		if !ok || err != nil || processAlive(pid) {
			continue
		}
		_ = os.RemoveAll(filepath.Join(tmp, e.Name()))
	}
}
