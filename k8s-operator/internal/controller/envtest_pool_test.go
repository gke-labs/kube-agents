/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"errors"
	"fmt"
	"os"
	"sync"
	"sync/atomic"
	"testing"

	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/envtest"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/envtestguard"
)

// The envtest pool (envtestPool) starts API servers ahead of the tests that
// will use them and stops them behind those tests, so neither the ~5 s an etcd
// and kube-apiserver take to come up nor the ~1 s they take to go down sits in
// the package's serial test time. Every test drawing from envtestPool still
// gets a server no other test has touched: the pool changes when a server is
// started, not who shares it. Namespace-isolated tests may instead opt into
// sharedEnvtest below to reuse one lazily started server across tests.
//
// Both only serve the operator's own CRD directory (envtestCRDDir), which is
// what all but a handful of the envtest tests ask for. A test that serves
// another schema starts its own server, as before.
//
// The servers are reaped by TestMain, after the last test. A run that never
// gets there (a -timeout panic, a test panic, an interrupt) leaves the warm
// pooled ones and the shared server running as well as the one a test held,
// where each test stopping its own left that one alone.
const (
	// envtestPoolStarters is how many servers are being started at once. A
	// start is about one core for about five seconds, and the test using the
	// previous server holds another, so two starters keep a four-core CI
	// runner busy without starving the test that is running.
	envtestPoolStarters = 2
	// envtestPoolReady is how many started servers wait for a test, on top of
	// the one each starter holds while the queue is full. Each idle server is
	// an etcd and a kube-apiserver, a few hundred MB together.
	envtestPoolReady = 2
	// envtestPoolOffEnvVar, set to anything, turns off both the pool and the
	// shared server, so every test starts and stops its own server inline: for
	// telling a pool or shared-server fault from a test's.
	envtestPoolOffEnvVar = "ENVTEST_POOL_OFF"
)

// warmEnvtest is one started server, or the error starting it gave. env is set
// either way: a start can fail after the control plane is up (the CRD
// install, say), and that server has to be stopped too.
type warmEnvtest struct {
	env *envtest.Environment
	cfg *rest.Config
	err error
}

type envtestPoolState struct {
	// first starts one starter, for the first test to ask; rest starts the
	// others, for the second. A run of one envtest test (`-run`) then starts
	// two servers and not the whole pool's worth.
	first sync.Once
	rest  sync.Once
	// ready carries started servers to the tests; readyCh publishes ready for
	// non-blocking peeks (tryTakeReady) without racing against first.Do; quit
	// ends the starters.
	ready   chan warmEnvtest
	readyCh atomic.Pointer[chan warmEnvtest]
	quit    chan struct{}
	// starters and stops are the goroutines TestMain waits for.
	starters sync.WaitGroup
	stops    sync.WaitGroup

	mu       sync.Mutex
	stopErrs []error
}

var envtestPool = &envtestPoolState{quit: make(chan struct{})}

func newDefaultEnvtest() *envtest.Environment {
	env := &envtest.Environment{
		CRDDirectoryPaths:     []string{envtestCRDDir},
		ErrorIfCRDPathMissing: true,
	}
	envtestguard.Wrap(env)
	return env
}

// start launches one starter on the first call and the others on the second.
// Lazily, so a run that selects no envtest test (`-run`, `-list`) starts no
// server at all, and a run that selects one does not fill the pool for it.
func (p *envtestPoolState) start() {
	launch := func(n int) {
		for range n {
			p.starters.Add(1)
			go p.fill()
		}
	}
	first := false
	p.first.Do(func() {
		first = true
		ch := make(chan warmEnvtest, envtestPoolReady)
		p.ready = ch
		p.readyCh.Store(&ch)
		launch(1)
	})
	if !first {
		p.rest.Do(func() { launch(envtestPoolStarters - 1) })
	}
}

// fill starts one server after another and queues each for a test, until
// TestMain closes quit. A start error is queued as well: the test that draws it
// fails with it, where a starter that swallowed it would leave that test
// waiting for a server that is not coming.
func (p *envtestPoolState) fill() {
	defer p.starters.Done()
	for {
		select {
		case <-p.quit:
			return
		default:
		}
		env := newDefaultEnvtest()
		cfg, err := env.Start()
		select {
		case p.ready <- warmEnvtest{env: env, cfg: cfg, err: err}:
		case <-p.quit:
			p.stopLater(env, "a server no test drew")
			return
		}
	}
}

// stopLater stops env off the calling test's clock. The error, if any, fails
// the run from TestMain, since the test it belonged to has finished by then;
// owner names that test in it. Stopping a server whose start failed before
// its control plane came up is a no-op.
func (p *envtestPoolState) stopLater(env *envtest.Environment, owner string) {
	p.stops.Add(1)
	go func() {
		defer p.stops.Done()
		if err := env.Stop(); err != nil {
			p.mu.Lock()
			p.stopErrs = append(p.stopErrs, fmt.Errorf("%s: %w", owner, err))
			p.mu.Unlock()
		}
	}()
}

// acquire hands t a started server serving the operator's CRDs and arranges
// for it to be stopped once t is done.
func (p *envtestPoolState) acquire(t *testing.T) *rest.Config {
	t.Helper()
	if os.Getenv(envtestPoolOffEnvVar) != "" {
		env := newDefaultEnvtest()
		cfg, err := env.Start()
		if err != nil {
			t.Fatalf("envtest start: %v", err)
		}
		t.Cleanup(func() {
			if err := env.Stop(); err != nil {
				t.Errorf("envtest stop: %v", err)
			}
		})
		return cfg
	}
	p.start()
	warm := <-p.ready
	name := t.Name()
	t.Cleanup(func() { p.stopLater(warm.env, name) })
	if warm.err != nil {
		t.Fatalf("envtest start: %v", warm.err)
	}
	return warm.cfg
}

// tryTakeReady pops an already-started server from the pool without starting
// the pool or blocking. In a full-package run where envtestPool is already
// warming servers, sharedEnvtest takes one immediately instead of launching a
// third concurrent control-plane startup alongside envtestPoolStarters.
func (p *envtestPoolState) tryTakeReady() (warmEnvtest, bool) {
	chp := p.readyCh.Load()
	if chp == nil {
		return warmEnvtest{}, false
	}
	select {
	case warm, ok := <-*chp:
		if !ok {
			return warmEnvtest{}, false
		}
		return warm, true
	default:
		return warmEnvtest{}, false
	}
}

// shutdown ends the starters, stops every server no test drew, waits for the
// servers still going down, and returns what any of those stops reported.
// TestMain calls it after the last test.
func (p *envtestPoolState) shutdown() error {
	close(p.quit)
	p.starters.Wait()
	if p.ready != nil {
		close(p.ready)
		for warm := range p.ready {
			p.stopLater(warm.env, "a server no test drew")
		}
	}
	p.stops.Wait()
	p.mu.Lock()
	defer p.mu.Unlock()
	return errors.Join(p.stopErrs...)
}

// sharedEnvtestState holds one lazily started API server shared by tests that
// isolate themselves into distinct namespaces (uniqueEnvtestNamespace) and
// clean up any cluster-visible objects (PlatformAgents, ClusterRoleBindings)
// in t.Cleanup. It is started only when a test calls startSharedEnvtest or
// startSharedEnvtestConfig, so runs that select unrelated tests pay no startup
// cost, and TestMain stops it after the last test.
type sharedEnvtestState struct {
	once sync.Once
	env  *envtest.Environment
	cfg  *rest.Config
	err  error
}

var (
	sharedEnvtest             = &sharedEnvtestState{}
	sharedEnvtestNamespaceSeq atomic.Uint64
)

func (s *sharedEnvtestState) acquire(t *testing.T) *rest.Config {
	t.Helper()
	if os.Getenv(envtestPoolOffEnvVar) != "" {
		return envtestPool.acquire(t)
	}
	s.once.Do(func() {
		if warm, ok := envtestPool.tryTakeReady(); ok {
			s.env, s.cfg, s.err = warm.env, warm.cfg, warm.err
			return
		}
		s.env = newDefaultEnvtest()
		s.cfg, s.err = s.env.Start()
	})
	if s.err != nil {
		t.Fatalf("envtest start: %v", s.err)
	}
	return rest.CopyConfig(s.cfg)
}

func (s *sharedEnvtestState) shutdown() error {
	if s.env == nil {
		return nil
	}
	if err := s.env.Stop(); err != nil {
		return fmt.Errorf("shared envtest: %w", err)
	}
	return nil
}

// requireEnvtestAssets skips t — loudly, naming envtestAssetsEnvVar — when the
// binaries are not configured, because envtest cannot start without them and a
// silent skip would leave envtest files looking like coverage they are not.
func requireEnvtestAssets(t *testing.T) {
	t.Helper()
	if os.Getenv(envtestAssetsEnvVar) == "" {
		t.Skipf("%s is unset: run through `make -C k8s-operator test`, or export it from `bin/setup-envtest use -p path`", envtestAssetsEnvVar)
	}
}

// newEnvtestClient builds a direct, uncached controller-runtime client to an
// envtest API server.
func newEnvtestClient(t *testing.T, cfg *rest.Config, scheme *runtime.Scheme) client.Client {
	t.Helper()
	cl, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatalf("envtest client: %v", err)
	}
	return cl
}

// startSharedEnvtestConfig returns a copy of the connection config for the
// package's lazily started shared envtest API server carrying the operator's
// CRDs. Callers must isolate themselves into distinct namespaces
// (uniqueEnvtestNamespace), avoid mutating cluster-scoped CRDs or admission
// policies, and clean up any PlatformAgents (boundAgentProfiles lists them
// cluster-wide) or cluster-scoped RBAC objects in t.Cleanup. Tests that create
// a PlatformAgent must stay serial (no t.Parallel()), because
// boundAgentProfiles selects the cluster's single oldest active agent.
func startSharedEnvtestConfig(t *testing.T) (*rest.Config, *runtime.Scheme) {
	t.Helper()
	requireEnvtestAssets(t)
	return sharedEnvtest.acquire(t), setupScheme()
}

// startSharedEnvtest is startSharedEnvtestConfig plus a direct, uncached client
// to the shared server.
func startSharedEnvtest(t *testing.T) (client.Client, *runtime.Scheme) {
	t.Helper()
	cfg, scheme := startSharedEnvtestConfig(t)
	return newEnvtestClient(t, cfg, scheme), scheme
}

// uniqueEnvtestNamespace returns a DNS-1123 namespace name unique within the
// test process, so shared-envtest tests do not collide across tests,
// -shuffle=on orderings, or -count=N repetitions (envtest runs no namespace
// controller to reclaim deleted Namespaces).
func uniqueEnvtestNamespace(prefix string) string {
	return fmt.Sprintf("%s-%d", prefix, sharedEnvtestNamespaceSeq.Add(1))
}
