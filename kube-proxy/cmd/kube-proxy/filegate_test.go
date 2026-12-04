package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"k8s.io/client-go/rest"

	"github.com/gke-labs/kube-agents/a2a/taskcred"
	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/tokenreview"
	"github.com/gke-labs/kube-agents/kube-proxy/taskgate"
)

// writeFileLater rewrites path with content and moves its modification time a second past
// the old one, so the reloader sees the change however fast the test runs.
func writeFileLater(t *testing.T, path, content string) {
	t.Helper()
	later := time.Now()
	if fi, err := os.Stat(path); err == nil {
		later = fi.ModTime().Add(time.Second)
	}
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(path, later, later); err != nil {
		t.Fatal(err)
	}
}

// watchClusters answers a watch with a body that stays open until the request's context
// ends, and signals each watch it opens; anything else gets an empty PodList.
type watchClusters struct {
	opened chan struct{}
}

type openBody struct{ ctx context.Context }

func (b openBody) Read([]byte) (int, error) {
	<-b.ctx.Done()
	return 0, io.EOF
}

func (openBody) Close() error { return nil }

func (u *watchClusters) RoundTripCluster(ctx context.Context, _ string, req *http.Request) (*http.Response, error) {
	resp := &http.Response{
		StatusCode: http.StatusOK,
		Header:     http.Header{"Content-Type": []string{testContentJSON}},
		Request:    req,
	}
	if req.URL.Query().Get("watch") != "true" {
		resp.Body = io.NopCloser(strings.NewReader(testPodList))
		return resp, nil
	}
	resp.Body = openBody{ctx}
	u.opened <- struct{}{}
	return resp, nil
}

// With the identity map in a file: IdentitiesEnv is ignored; a reload that drops a worker
// closes its open watch and refuses its next request, and one that adds a worker admits it,
// all without a restart.
func TestFileGateReloadsWorkersAndClosesARemovedWorkersWatch(t *testing.T) {
	const (
		workerPod    = "auditor-read-x7k2p"
		workerPodUID = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"
	)
	clearServerEnv(t)
	logger := slog.New(slog.DiscardHandler)
	kp, err := taskcred.NewSigningKey()
	if err != nil {
		t.Fatal(err)
	}
	pub, err := kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "identities.json")
	writeFileLater(t, path, testIdentityMap)
	unmappedMap := `{"` + testUnmapped + `": {"profile": "auditor", "tier": "read"}}`

	opts, run, err := options(nil, envOf(map[string]string{
		taskgate.IdentitiesFileEnv: path,
		// The file wins: a map in the environment names only testUnmapped, who must be refused.
		taskgate.IdentitiesEnv:      unmappedMap,
		taskgate.SigningKeysEnv:     pub,
		taskgate.ProfileAudienceEnv: testAudience,
	}), logger)
	if err != nil {
		t.Fatalf("options: %v", err)
	}
	if len(opts.AudienceCallers) != 0 || opts.Streams == nil || len(opts.Collectors) == 0 {
		t.Fatalf("file mode: AudienceCallers %v Streams %v Collectors %d, want only the reloadable set, streams and collectors",
			opts.AudienceCallers, opts.Streams, len(opts.Collectors))
	}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	go run(ctx)

	api := newTestAPIServer(t, map[string]testCaller{
		testWorkerToken:   {testWorker, testAudience, "agents", workerPod, workerPodUID},
		testUnmappedToken: {testUnmapped, testAudience, "agents", "unmapped-read-0", "unmapped-uid"},
	})
	authn, err := tokenreview.NewAuthenticator(tokenreview.Config{
		Kubernetes:                &rest.Config{Host: api.URL},
		Audience:                  testOwnAudience,
		AllowedCallers:            []string{testNonWorker},
		ReloadableAudienceCallers: opts.ReloadableAudienceCallers,
		Logger:                    logger,
	})
	if err != nil {
		t.Fatalf("NewAuthenticator: %v", err)
	}
	clusters := &watchClusters{opened: make(chan struct{}, 1)}
	h, err := k8sapiproxy.NewHandler(k8sapiproxy.Config{
		Authenticator:      authn,
		Authorize:          opts.Authorize,
		ExtraCallerHeaders: opts.ExtraCallerHeaders,
		CallerLimits:       opts.CallerLimits,
		Streams:            opts.Streams,
		Upstream:           clusters,
		Policy:             k8sapiproxy.Policy{Mode: k8sapiproxy.ModeReadOnlyWithDryRun, RedactSecrets: true},
		Logger:             logger,
	})
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}
	credential, err := taskcred.Mint(kp, taskcred.Claims{
		Task:     "task-1",
		Profile:  "auditor",
		Tier:     "read",
		Pod:      workerPod,
		PodUID:   workerPodUID,
		Audience: taskcred.AudienceCredentialProxy,
		Expires:  time.Now().Add(testTTL),
		Target:   &taskcred.Target{Project: "proj-a", Location: "us-central1", Cluster: "cluster-a"},
	})
	if err != nil {
		t.Fatalf("Mint: %v", err)
	}
	request := func(ctx context.Context, token, query string) *http.Request {
		req := httptest.NewRequestWithContext(ctx, http.MethodGet, "/clusters/"+testClusterID+testPodsPath+query, nil)
		req.Header.Set("Authorization", "Bearer "+token)
		req.Header.Set(taskgate.CredentialHeader, credential)
		return req
	}
	get := func(token string) int {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, request(context.Background(), token, ""))
		return rec.Code
	}

	if got := get(testWorkerToken); got != http.StatusOK {
		t.Fatalf("the file's worker: code = %d, want 200", got)
	}
	if got := get(testUnmappedToken); got != http.StatusUnauthorized {
		t.Errorf("a worker named only in %s: code = %d, want 401: the file is the only source", taskgate.IdentitiesEnv, got)
	}

	// The test's own context ends the watch if an assertion fails first.
	watchCtx, endWatch := context.WithCancel(context.Background())
	t.Cleanup(endWatch)
	done := make(chan struct{})
	go func() {
		defer close(done)
		h.ServeHTTP(httptest.NewRecorder(), request(watchCtx, testWorkerToken, "?watch=true"))
	}()
	select {
	case <-clusters.opened:
	case <-time.After(5 * time.Second):
		t.Fatal("the worker's watch never reached its cluster")
	}

	// The reload drops testWorker and adds testUnmapped.
	writeFileLater(t, path, unmappedMap)
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("the removed worker's watch is still open after the reload")
	}
	if got := get(testWorkerToken); got != http.StatusUnauthorized {
		t.Errorf("the removed worker after the reload: code = %d, want 401", got)
	}
	// testUnmapped is now a worker: authenticated, and met by the gate, which refuses its
	// credential (minted for testWorker's pod) rather than passing it.
	if got := get(testUnmappedToken); got != http.StatusForbidden {
		t.Errorf("the added worker after the reload: code = %d, want 403 from the gate", got)
	}
}

// A file missing at startup is no reason to stop: the gate is on with no workers.
func TestFileGateStartsWithAMissingFile(t *testing.T) {
	opts, run, err := options(nil, envOf(map[string]string{
		taskgate.IdentitiesFileEnv:  filepath.Join(t.TempDir(), "absent.json"),
		taskgate.ProfileAudienceEnv: testAudience,
	}), slog.New(slog.DiscardHandler))
	if err != nil || run == nil {
		t.Fatalf("options: run %v err %v, want a server", run != nil, err)
	}
	set, ok := opts.ReloadableAudienceCallers[testAudience]
	if !ok || set.Has(testWorker) {
		t.Errorf("ReloadableAudienceCallers = %v, want an empty set for the profile audience", opts.ReloadableAudienceCallers)
	}
	if opts.Authorize == nil {
		t.Error("the gate is off with the file set and the audience on")
	}
}

// staleAuthenticator admits the worker whatever the caller set says, standing in for a
// request that authenticated against the map before a reload took the worker out.
type staleAuthenticator struct{ pod, podUID string }

func (a staleAuthenticator) AuthenticateRequest(*http.Request) (*k8sapiproxy.CallerIdentity, error) {
	return &k8sapiproxy.CallerIdentity{Username: testWorker, Extra: map[string][]string{
		"authentication.kubernetes.io/pod-name": {a.pod},
		"authentication.kubernetes.io/pod-uid":  {a.podUID},
	}}, nil
}

type reasonSink struct {
	mu      sync.Mutex
	reasons []k8sapiproxy.RejectionReason
}

func (s *reasonSink) Record(_ context.Context, ev k8sapiproxy.AuditEvent) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.reasons = append(s.reasons, ev.Reason)
}

func (s *reasonSink) last() k8sapiproxy.RejectionReason {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.reasons) == 0 {
		return ""
	}
	return s.reasons[len(s.reasons)-1]
}

// A worker that got past authentication before a reload dropped it is refused by the gate
// with its task's own valid credential, not passed as a caller outside the map.
func TestFileGateRefusesAWorkerAuthenticatedBeforeTheReload(t *testing.T) {
	const (
		workerPod    = "auditor-read-x7k2p"
		workerPodUID = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"
	)
	clearServerEnv(t)
	logger := slog.New(slog.DiscardHandler)
	kp, err := taskcred.NewSigningKey()
	if err != nil {
		t.Fatal(err)
	}
	pub, err := kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "identities.json")
	writeFileLater(t, path, testIdentityMap)
	opts, run, err := options(nil, envOf(map[string]string{
		taskgate.IdentitiesFileEnv:  path,
		taskgate.SigningKeysEnv:     pub,
		taskgate.ProfileAudienceEnv: testAudience,
	}), logger)
	if err != nil {
		t.Fatalf("options: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	go run(ctx)

	audit := &reasonSink{}
	h, err := k8sapiproxy.NewHandler(k8sapiproxy.Config{
		Authenticator:      staleAuthenticator{workerPod, workerPodUID},
		Authorize:          opts.Authorize,
		ExtraCallerHeaders: opts.ExtraCallerHeaders,
		Streams:            opts.Streams,
		Upstream:           &watchClusters{opened: make(chan struct{}, 1)},
		Policy:             k8sapiproxy.Policy{Mode: k8sapiproxy.ModeReadOnlyWithDryRun, RedactSecrets: true},
		Logger:             logger,
		Audit:              audit,
	})
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}
	credential, err := taskcred.Mint(kp, taskcred.Claims{
		Task:     "task-1",
		Profile:  "auditor",
		Tier:     "read",
		Pod:      workerPod,
		PodUID:   workerPodUID,
		Audience: taskcred.AudienceCredentialProxy,
		Expires:  time.Now().Add(testTTL),
		Target:   &taskcred.Target{Project: "proj-a", Location: "us-central1", Cluster: "cluster-a"},
	})
	if err != nil {
		t.Fatalf("Mint: %v", err)
	}
	get := func() int {
		req := httptest.NewRequest(http.MethodGet, "/clusters/"+testClusterID+testPodsPath, nil)
		req.Header.Set(taskgate.CredentialHeader, credential)
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		return rec.Code
	}
	if got := get(); got != http.StatusOK {
		t.Fatalf("before the reload: code = %d, want 200", got)
	}
	writeFileLater(t, path, `{"`+testUnmapped+`": {"profile": "auditor", "tier": "read"}}`)
	deadline := time.Now().Add(10 * time.Second)
	for opts.ReloadableAudienceCallers[testAudience].Has(testWorker) {
		if time.Now().After(deadline) {
			t.Fatal("the reload never happened")
		}
		time.Sleep(20 * time.Millisecond)
	}
	if got := get(); got != http.StatusForbidden {
		t.Errorf("after the reload: code = %d, want 403 from the gate", got)
	}
	if got := audit.last(); got != taskgate.ReasonTaskCredential {
		t.Errorf("audit reason = %q, want %q", got, taskgate.ReasonTaskCredential)
	}
}

// The identity file without the profile audience is no reason to stop, since that would take
// every agent's kubectl down over a render slip. The proxy serves, admits no worker, never
// reads the file, logs the problem, and reports the generation as unconfigured, so nothing
// waiting for it to load a map sees one loaded.
func TestFileGateWithoutTheAudienceServesUnconfigured(t *testing.T) {
	var logs strings.Builder
	logger := slog.New(slog.NewTextHandler(&logs, nil))
	path := filepath.Join(t.TempDir(), "identities.json")
	writeFileLater(t, path, "not json")
	opts, run, err := options(nil, envOf(map[string]string{taskgate.IdentitiesFileEnv: path}), logger)
	if err != nil || run == nil {
		t.Fatalf("options: run %v err %v, want a server", run != nil, err)
	}
	if opts.Authorize != nil || len(opts.ReloadableAudienceCallers) != 0 || len(opts.AudienceCallers) != 0 || opts.Streams != nil {
		t.Errorf("opts = %+v, want no gate and no profile audience", opts)
	}
	if !strings.Contains(logs.String(), gateUnconfiguredMessage) {
		t.Errorf("log = %s, want the unconfigured message", logs.String())
	}
	reg := prometheus.NewPedanticRegistry()
	for _, c := range opts.Collectors {
		if err := reg.Register(c); err != nil {
			t.Fatal(err)
		}
	}
	families, err := reg.Gather()
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, fam := range families {
		for _, m := range fam.GetMetric() {
			for _, l := range m.GetLabel() {
				got = append(got, fam.GetName()+"="+l.GetValue())
			}
			if c := m.GetCounter(); c != nil && c.GetValue() != 0 {
				t.Errorf("%s = %v, want 0: the file must not be read", fam.GetName(), c.GetValue())
			}
		}
	}
	if want := []string{"kubeagents_kube_proxy_profile_gate_info=" + taskgate.UnconfiguredGeneration}; !slices.Equal(got, want) {
		t.Errorf("labels = %v, want %v", got, want)
	}
}

// The binary pins the file to IdentitiesSHA256Env: a file whose hash differs loads nothing.
func TestFileGatePinsTheFileToTheRenderedHash(t *testing.T) {
	path := filepath.Join(t.TempDir(), "identities.json")
	writeFileLater(t, path, testIdentityMap)
	sum := sha256.Sum256([]byte(`{"other": 1}`))
	opts, _, err := options(nil, envOf(map[string]string{
		taskgate.IdentitiesFileEnv:   path,
		taskgate.IdentitiesSHA256Env: hex.EncodeToString(sum[:]),
		taskgate.ProfileAudienceEnv:  testAudience,
	}), slog.New(slog.DiscardHandler))
	if err != nil {
		t.Fatalf("options: %v", err)
	}
	if opts.ReloadableAudienceCallers[testAudience].Has(testWorker) {
		t.Error("a file whose hash is not the rendered one was loaded")
	}
	sum = sha256.Sum256([]byte(testIdentityMap))
	opts, _, err = options(nil, envOf(map[string]string{
		taskgate.IdentitiesFileEnv:   path,
		taskgate.IdentitiesSHA256Env: hex.EncodeToString(sum[:]),
		taskgate.ProfileAudienceEnv:  testAudience,
	}), slog.New(slog.DiscardHandler))
	if err != nil {
		t.Fatalf("options: %v", err)
	}
	if !opts.ReloadableAudienceCallers[testAudience].Has(testWorker) {
		t.Error("the file with the rendered hash was not loaded")
	}
}
