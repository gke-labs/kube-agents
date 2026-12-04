package main

import (
	"context"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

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
