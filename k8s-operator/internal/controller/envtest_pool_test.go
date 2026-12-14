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
	"os"
	"sync"
	"testing"

	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
)

// The envtest pool starts API servers ahead of the tests that will use them and
// stops them behind those tests, so neither the ~5 s an etcd and kube-apiserver
// take to come up nor the ~1 s they take to go down sits in the package's
// serial test time. Every test still gets a server no other test has touched:
// the pool changes when a server is started, not who shares it.
//
// It only serves the operator's own CRD directory (envtestCRDDir), which is
// what all but a handful of the envtest tests ask for. A test that serves
// another schema starts its own server, as before.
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
	// envtestPoolOffEnvVar, set to anything, turns the pool off, so every test
	// starts and stops its own server inline: for telling a pool fault from a
	// test's.
	envtestPoolOffEnvVar = "ENVTEST_POOL_OFF"
)

// warmEnvtest is one started server, or the error starting it gave.
type warmEnvtest struct {
	env *envtest.Environment
	cfg *rest.Config
	err error
}

type envtestPoolState struct {
	once sync.Once
	// ready carries started servers to the tests; quit ends the starters.
	ready chan warmEnvtest
	quit  chan struct{}
	// starters and stops are the goroutines TestMain waits for.
	starters sync.WaitGroup
	stops    sync.WaitGroup

	mu       sync.Mutex
	stopErrs []error
}

var envtestPool = &envtestPoolState{quit: make(chan struct{})}

func newDefaultEnvtest() *envtest.Environment {
	return &envtest.Environment{
		CRDDirectoryPaths:     []string{envtestCRDDir},
		ErrorIfCRDPathMissing: true,
	}
}

// start launches the starters on the first call. Lazily, so a run that selects
// no envtest test (`-run`, `-list`) starts no server at all.
func (p *envtestPoolState) start() {
	p.once.Do(func() {
		p.ready = make(chan warmEnvtest, envtestPoolReady)
		for range envtestPoolStarters {
			p.starters.Add(1)
			go p.fill()
		}
	})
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
			if err == nil {
				p.stopLater(env)
			}
			return
		}
	}
}

// stopLater stops env off the calling test's clock. The error, if any, fails
// the run from TestMain, since the test it belonged to has finished by then.
func (p *envtestPoolState) stopLater(env *envtest.Environment) {
	p.stops.Add(1)
	go func() {
		defer p.stops.Done()
		if err := env.Stop(); err != nil {
			p.mu.Lock()
			p.stopErrs = append(p.stopErrs, err)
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
	if warm.err != nil {
		t.Fatalf("envtest start: %v", warm.err)
	}
	t.Cleanup(func() { p.stopLater(warm.env) })
	return warm.cfg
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
			if warm.err == nil {
				p.stopLater(warm.env)
			}
		}
	}
	p.stops.Wait()
	p.mu.Lock()
	defer p.mu.Unlock()
	return errors.Join(p.stopErrs...)
}
