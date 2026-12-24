// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	container "google.golang.org/api/container/v1"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
)

// realMainStopAfter bounds a test that runs realMain until a log line.
const realMainStopAfter = 20 * time.Second

// refusingURL returns a loopback URL nothing listens on. On Linux the test
// holds the port until it ends (held_addr_linux_test.go), so no later listener
// in this process or another test can be given the same ephemeral port.
func refusingURL(t *testing.T) string {
	t.Helper()
	return "http://" + holdLoopbackAddr(t).addr
}

// writeKubeconfig writes a kubeconfig that parses and points at server.
func writeKubeconfig(t *testing.T, server string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "kubeconfig")
	cfg := "apiVersion: v1\nkind: Config\nclusters:\n- name: c\n  cluster:\n    server: " + server +
		"\ncontexts:\n- name: c\n  context:\n    cluster: c\n    user: u\ncurrent-context: c\nusers:\n- name: u\n  user:\n    token: t\n"
	if err := os.WriteFile(path, []byte(cfg), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// waitForLog polls logs until line appears or realMainStopAfter passes.
func waitForLog(logs *lockedBuffer, line string) {
	waitForLogUntil(logs, line, nil)
}

// waitForLogUntil polls logs until line appears, done closes, or
// realMainStopAfter passes. It reports whether line appeared.
func waitForLogUntil(logs *lockedBuffer, line string, done <-chan struct{}) bool {
	deadline := time.NewTimer(realMainStopAfter)
	defer deadline.Stop()
	tick := time.NewTicker(10 * time.Millisecond)
	defer tick.Stop()
	for {
		if strings.Contains(logs.String(), line) {
			return true
		}
		select {
		case <-done:
			return strings.Contains(logs.String(), line)
		case <-deadline.C:
			return strings.Contains(logs.String(), line)
		case <-tick.C:
		}
	}
}

// sigtermWhenLogged stops a running realMain, which exits on SIGTERM, once
// line is logged or realMainStopAfter passes. Calling the returned stop
// function unblocks the helper early without sending SIGTERM when realMain
// returns before line appears. The test registers for SIGTERM too, and keeps
// that registration until the helper exits, so the signal cannot kill the test
// binary after realMain has returned.
func sigtermWhenLogged(t *testing.T, logs *lockedBuffer, line string) func() {
	t.Helper()
	sigs := make(chan os.Signal, 1)
	signal.Notify(sigs, syscall.SIGTERM)
	done := make(chan struct{})
	var stopOnce sync.Once
	stop := func() { stopOnce.Do(func() { close(done) }) }
	sent := make(chan struct{})
	go func() {
		defer close(sent)
		waitForLogUntil(logs, line, done)
		select {
		case <-done:
			return
		default:
			_ = syscall.Kill(os.Getpid(), syscall.SIGTERM)
		}
	}()
	t.Cleanup(func() {
		stop()
		<-sent
		signal.Stop(sigs)
	})
	return stop
}

// The Hermes API answers 401 to a caller without its key. That still proves
// the gateway is listening, which is all the wait asks.
func TestWaitForGateway_AnyHTTPAnswerIsReady(t *testing.T) {
	var gotPath string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.RequestURI()
		w.WriteHeader(http.StatusUnauthorized)
	}))
	defer srv.Close()

	if !waitForGateway(context.Background(), srv.URL, time.Second, 10*time.Millisecond) {
		t.Fatal("waitForGateway = false for a gateway answering 401; want true")
	}
	if gotPath != gatewayProbePath {
		t.Errorf("probe path = %q; want %q", gotPath, gatewayProbePath)
	}
}

func TestWaitForGateway_WaitsUntilTheGatewayBinds(t *testing.T) {
	held := holdLoopbackAddr(t)
	url := "http://" + held.addr
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	srv := &http.Server{
		Handler:           http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}),
		ReadHeaderTimeout: realMainStopAfter,
	}
	bindErr := make(chan error, 1)
	stopStart := make(chan struct{})
	serveDone := make(chan struct{})
	go func() {
		defer close(serveDone)
		timer := time.NewTimer(100 * time.Millisecond)
		defer timer.Stop()
		select {
		case <-timer.C:
		case <-stopStart:
			return
		}
		ln, err := held.listen()
		if err != nil {
			bindErr <- err
			cancel()
			return
		}
		_ = srv.Serve(ln)
	}()
	t.Cleanup(func() {
		close(stopStart)
		_ = srv.Close()
		<-serveDone
	})

	if !waitForGateway(ctx, url, realMainStopAfter, 10*time.Millisecond) {
		select {
		case err := <-bindErr:
			if !heldAddrIsExclusive {
				t.Skipf("the port was taken in between: %v", err)
			}
			t.Fatalf("listen on the held address: %v", err)
		default:
		}
		t.Fatal("waitForGateway = false for a gateway that binds after 100ms; want true")
	}
}

func TestWaitForGateway_GivesUpAtTheLimit(t *testing.T) {
	logs := captureLog(t)
	url := refusingURL(t)
	start := time.Now()
	if waitForGateway(context.Background(), url, 50*time.Millisecond, 10*time.Millisecond) {
		t.Fatal("waitForGateway = true with nothing listening; want false")
	}
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Errorf("waitForGateway took %s past a 50ms limit", elapsed)
	}
	// The ALERT carries the probe's error, so the reason the gateway did not
	// answer is in the log rather than left to the reader.
	if got := logs.String(); !strings.Contains(got, "last probe:") || !strings.Contains(got, "connection refused") {
		t.Errorf("ALERT line does not carry the probe error:\n%s", got)
	}
}

func TestWaitForGateway_StopsOnShutdown(t *testing.T) {
	url := refusingURL(t)
	ctx, cancel := context.WithCancel(context.Background())
	time.AfterFunc(50*time.Millisecond, cancel)
	start := time.Now()
	if waitForGateway(ctx, url, time.Hour, 10*time.Millisecond) {
		t.Fatal("waitForGateway = true after shutdown; want false")
	}
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Errorf("waitForGateway took %s to stop after its context ended", elapsed)
	}
}

func TestValidate_GatewayFlags(t *testing.T) {
	base := func() flags {
		return flags{
			daemonURL:   "http://localhost:8699",
			tokenEnv:    "TOKEN",
			mode:        "per-incident",
			owner:       "watcher",
			dedupWindow: 1,
			clusterName: "c",
			gatewayURL:  "http://127.0.0.1:8642",
			gatewayWait: time.Minute,
		}
	}

	if f := base(); f.validate() != nil {
		t.Fatalf("unexpected error: %v", f.validate())
	}

	f := base()
	f.gatewayWait = 0
	if err := f.validate(); err == nil || !strings.Contains(err.Error(), "--gateway-wait") {
		t.Errorf("zero --gateway-wait: got %v; want a --gateway-wait error", err)
	}

	f = base()
	f.gatewayURL += "/"
	if err := f.validate(); err == nil || !strings.Contains(err.Error(), "--gateway-url") {
		t.Errorf("trailing slash: got %v; want a --gateway-url error", err)
	}

	for _, bad := range []string{"localhost:8642", "127.0.0.1:8642", "ftp://127.0.0.1:8642", "http:8642"} {
		f = base()
		f.gatewayURL = bad
		if err := f.validate(); err == nil || !strings.Contains(err.Error(), "--gateway-url") {
			t.Errorf("--gateway-url=%q: got %v; want a --gateway-url error", bad, err)
		}
	}
}

func TestParseFlags_GatewayDefaults(t *testing.T) {
	f, err := parseFlags(nil)
	if err != nil {
		t.Fatalf("parseFlags: %v", err)
	}
	if f.gatewayURL != "" {
		t.Errorf("--gateway-url default = %q; want empty (no wait)", f.gatewayURL)
	}
	if f.gatewayWait != 35*time.Minute {
		t.Errorf("--gateway-wait default = %s; want 35m", f.gatewayWait)
	}
}

// realMain must start no informer until the gateway wait ends. The informers
// are started per cluster after the wait, and each logs a "starting" line, so
// the time between the wait's ALERT and that line is the hold.
func TestRealMain_HoldsTheInformersUntilTheGatewayWaitEnds(t *testing.T) {
	logs := captureLog(t)
	t.Setenv("WATCHER_TEST_TOKEN", "token")
	url := refusingURL(t)
	kubeconfig := writeKubeconfig(t, "http://127.0.0.1:1")
	const wait = time.Second

	type scrapeResult struct {
		addr string
		body string
		err  error
	}
	scraped := make(chan scrapeResult, 1)
	scrapeDone := make(chan struct{})
	realMainDone := make(chan struct{})
	var closeRealMainOnce sync.Once
	closeRealMainDone := func() { closeRealMainOnce.Do(func() { close(realMainDone) }) }
	go func() {
		defer close(scrapeDone)
		if !waitForLogUntil(logs, "waiting up to", realMainDone) {
			scraped <- scrapeResult{err: errors.New("log never showed the gateway wait")}
			return
		}
		const metricsLogPrefix = "/metrics listening on "
		_, after, ok := strings.Cut(logs.String(), metricsLogPrefix)
		if !ok {
			scraped <- scrapeResult{err: errors.New("log lacks /metrics listening address")}
			return
		}
		fields := strings.Fields(after)
		if len(fields) == 0 {
			scraped <- scrapeResult{err: errors.New("empty /metrics listening address in log")}
			return
		}
		metricsAddr := fields[0]
		client := &http.Client{
			Timeout:   realMainStopAfter,
			Transport: &http.Transport{Proxy: nil},
		}
		resp, err := client.Get("http://" + metricsAddr + "/metrics")
		if err != nil {
			scraped <- scrapeResult{addr: metricsAddr, err: err}
			return
		}
		defer resp.Body.Close()
		b, err := io.ReadAll(resp.Body)
		scraped <- scrapeResult{addr: metricsAddr, body: string(b), err: err}
	}()

	sigs := make(chan os.Signal, 1)
	signal.Notify(sigs, syscall.SIGTERM)
	termDone := make(chan struct{})
	go func() {
		defer close(termDone)
		waitForLogUntil(logs, "starting: preflight", realMainDone)
		<-scrapeDone
		select {
		case <-realMainDone:
			return
		default:
			_ = syscall.Kill(os.Getpid(), syscall.SIGTERM)
		}
	}()
	t.Cleanup(func() {
		closeRealMainDone()
		<-termDone
		<-scrapeDone
		signal.Stop(sigs)
	})

	err := realMain([]string{
		"--daemon-url", "http://127.0.0.1:1", "--token-env", "WATCHER_TEST_TOKEN", "--owner", "watcher",
		"--kubeconfig", kubeconfig, "--cluster-name", "x",
		"--gateway-url", url, "--gateway-wait", wait.String(), "--metrics-addr", "127.0.0.1:0",
	})
	closeRealMainDone()
	if err != nil {
		t.Fatalf("realMain: %v", err)
	}
	// Registered at 0 during the wait: an absent series would read as no
	// watcher at all to an absent() alert and to status.usage, and
	// watch_set_ready is already 1 because buildWatchSet finished.
	res := <-scraped
	if res.err != nil {
		t.Fatalf("scrape /metrics during gateway wait: %v\nlogs:\n%s", res.err, logs.String())
	}
	if res.addr == strings.TrimPrefix(url, "http://") {
		t.Fatalf("/metrics bound the refusing --gateway-url address %s", res.addr)
	}
	if !strings.Contains(res.body, `k8s_event_watcher_cluster_up{cluster="x",location="",project=""} 0`) {
		t.Errorf("cluster_up is not published at 0 during the gateway wait; /metrics:\n%s", res.body)
	}
	if !strings.Contains(res.body, watchSetReadyMetric+" 1") {
		t.Errorf("watch_set_ready is not 1 during the gateway wait; /metrics:\n%s", res.body)
	}
	got := logs.String()
	alert := strings.Index(got, "did not answer within")
	start := strings.Index(got, "starting: preflight")
	if alert < 0 || start < 0 {
		t.Fatalf("log lacks the wait's ALERT line or the informer start:\n%s", got)
	}
	if start < alert {
		t.Errorf("an informer started before the gateway wait ended:\n%s", got)
	}
}

// A watch set that cannot be built must still exit at once, so the
// entrypoint's supervisor counts it as a failed start and raises its ALERT.
func TestRealMain_AnUnbuildableWatchSetDoesNotWaitForTheGateway(t *testing.T) {
	logs := captureLog(t)
	t.Setenv("WATCHER_TEST_TOKEN", "token")
	badKubeconfig := filepath.Join(t.TempDir(), "kubeconfig")
	if err := os.WriteFile(badKubeconfig, []byte("not: [a kubeconfig"), 0o600); err != nil {
		t.Fatal(err)
	}
	url := refusingURL(t)
	const wait = 2 * time.Second

	start := time.Now()
	err := realMain([]string{
		"--daemon-url", "http://127.0.0.1:1", "--token-env", "WATCHER_TEST_TOKEN", "--owner", "watcher",
		"--kubeconfig", badKubeconfig, "--cluster-name", "x",
		"--gateway-url", url, "--gateway-wait", wait.String(),
	})
	if err == nil || !strings.Contains(err.Error(), "kubeconfig") {
		t.Fatalf("want realMain to stop on the kubeconfig, got err=%v", err)
	}
	if strings.Contains(logs.String(), "waiting up to") || time.Since(start) >= wait {
		t.Errorf("realMain waited for the gateway before reporting an unbuildable watch set:\n%s", logs.String())
	}
}

// --dry-run makes no daemon call, so there is no triage turn to wait for.
func TestRealMain_DryRunDoesNotWaitForTheGateway(t *testing.T) {
	logs := captureLog(t)
	url := refusingURL(t)
	stop := sigtermWhenLogged(t, logs, "starting: preflight")
	defer stop()

	start := time.Now()
	if err := realMain([]string{
		"--dry-run", "--kubeconfig", writeKubeconfig(t, "http://127.0.0.1:1"), "--cluster-name", "x",
		"--gateway-url", url, "--gateway-wait", time.Hour.String(),
	}); err != nil {
		t.Fatalf("realMain: %v", err)
	}
	if strings.Contains(logs.String(), "waiting up to") {
		t.Errorf("--dry-run waited for the gateway:\n%s", logs.String())
	}
	if elapsed := time.Since(start); elapsed > 4*time.Second {
		t.Errorf("--dry-run took %s to start its informer", elapsed)
	}
}

// A /metrics scrape during buildWatchSet must see watch_set_ready=0 with no
// cluster_up series so the poller holds existing fleet gauges; once
// buildWatchSet finishes (even with no --gateway-url), cluster_up=0 is
// published for every initial cluster before watch_set_ready becomes 1.
func TestRealMain_WatchSetReadyTracksBuildWatchSet(t *testing.T) {
	logs := captureLog(t)
	stubGKE(t)
	origDescribe := discovery.Describe
	entered := make(chan struct{})
	release := make(chan struct{})
	var enterOnce sync.Once
	discovery.Describe = func(ctx context.Context, id clusterprofiles.Identity) (*container.Cluster, error) {
		enterOnce.Do(func() { close(entered) })
		<-release
		return origDescribe(ctx, id)
	}

	dir := t.TempDir()
	writeClusterProfile(t, dir, "cluster-projA-prod-us-central1", "projA", "prod", "us-central1")

	sigs := make(chan os.Signal, 1)
	signal.Notify(sigs, syscall.SIGTERM)
	t.Cleanup(func() { signal.Stop(sigs) })

	var releaseOnce, termOnce sync.Once
	closeRelease := func() { releaseOnce.Do(func() { close(release) }) }
	sendSIGTERM := func() { termOnce.Do(func() { _ = syscall.Kill(os.Getpid(), syscall.SIGTERM) }) }
	var mainErr error
	done := make(chan struct{})
	go func() {
		defer close(done)
		mainErr = realMain([]string{
			"--dry-run", "--profiles-dir", dir, "--metrics-addr", "127.0.0.1:0",
		})
	}()
	t.Cleanup(func() {
		closeRelease()
		select {
		case <-done:
			// Already exited; avoid sending an extra SIGTERM that can race with signal.Stop.
		default:
			sendSIGTERM()
			<-done
		}
	})

	<-entered
	const metricsLogPrefix = "/metrics listening on "
	waitForLog(logs, metricsLogPrefix)
	logSnapshot := logs.String()
	_, after, ok := strings.Cut(logSnapshot, metricsLogPrefix)
	if !ok {
		t.Fatalf("metrics listener did not log %q:\n%s", metricsLogPrefix, logSnapshot)
	}
	metricsAddr := strings.Fields(after)[0]
	resp, err := http.Get("http://" + metricsAddr + "/metrics")
	if err != nil {
		t.Fatalf("GET /metrics during buildWatchSet: %v", err)
	}
	earlyBytes, err := io.ReadAll(resp.Body)
	resp.Body.Close()
	if err != nil {
		t.Fatalf("read /metrics during buildWatchSet: %v", err)
	}
	early := string(earlyBytes)
	if !strings.Contains(early, watchSetReadyMetric+" 0") {
		t.Errorf("watch_set_ready is not 0 during buildWatchSet; /metrics:\n%s", early)
	}
	if strings.Contains(early, "k8s_event_watcher_cluster_up{") {
		t.Errorf("cluster_up was already published during buildWatchSet; /metrics:\n%s", early)
	}

	closeRelease()
	waitForLog(logs, "watching 1 cluster(s)")
	resp, err = http.Get("http://" + metricsAddr + "/metrics")
	if err != nil {
		t.Fatalf("GET /metrics after buildWatchSet: %v", err)
	}
	readyBytes, err := io.ReadAll(resp.Body)
	resp.Body.Close()
	if err != nil {
		t.Fatalf("read /metrics after buildWatchSet: %v", err)
	}
	ready := string(readyBytes)
	if !strings.Contains(ready, watchSetReadyMetric+" 1") {
		t.Errorf("watch_set_ready is not 1 after buildWatchSet; /metrics:\n%s", ready)
	}
	if !strings.Contains(ready, `k8s_event_watcher_cluster_up{cluster="prod",location="us-central1",project="projA"}`) {
		t.Errorf("cluster_up was not published before watch_set_ready=1; /metrics:\n%s", ready)
	}

	sendSIGTERM()
	select {
	case <-done:
		if mainErr != nil {
			t.Fatalf("realMain: %v", mainErr)
		}
	case <-time.After(realMainStopAfter):
		t.Fatal("realMain did not exit after SIGTERM")
	}
}
