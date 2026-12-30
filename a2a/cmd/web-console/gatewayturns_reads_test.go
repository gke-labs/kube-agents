package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// agentAPICounter is an agent API stand-in that counts every request, so a
// test can assert the console made none.
func agentAPICounter(t *testing.T) (*httptest.Server, *atomic.Int32) {
	t.Helper()
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{}`))
	}))
	t.Cleanup(srv.Close)
	return srv, &hits
}

func TestWithGatewayTurnsTheStatusReadsNoAgentAPI(t *testing.T) {
	api, hits := agentAPICounter(t)
	s := newServer(config{HermesURL: api.URL})
	s.door = &consoleDoor{}

	rec := httptest.NewRecorder()
	s.handleStatus(rec, httptest.NewRequest(http.MethodGet, "/api/status", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var got statusResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if n := hits.Load(); n != 0 {
		t.Fatalf("agent API requests = %d, want 0 with gateway turns", n)
	}
	// The chip reads the gateway instead (#9348): with no bus here, it says so.
	if got.Door != doorGateway || got.Agent.Healthy || got.Agent.Detail != gatewayBusDownDetail {
		t.Fatalf("status = %+v, want door %q and agent detail %q", got, doorGateway, gatewayBusDownDetail)
	}
	if strings.Contains(got.Agent.Detail, "unreachable") {
		t.Fatalf("agent detail %q says unreachable", got.Agent.Detail)
	}
}

func TestWithGatewayTurnsTheScopeReadsNoAgentAPI(t *testing.T) {
	api, hits := agentAPICounter(t)
	s := newServer(config{HermesURL: api.URL, ProjectID: "host-project", ClusterName: "host-cluster", Location: "us-central1"})
	s.door = &consoleDoor{}

	rec := httptest.NewRecorder()
	s.handleScope(rec, httptest.NewRequest(http.MethodGet, "/api/scope", nil))
	var got scopeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if n := hits.Load(); n != 0 {
		t.Fatalf("agent API requests = %d, want 0 with gateway turns", n)
	}
	if got.EventWatcher.Status != watcherStatusUnavailable || got.EventWatcher.Detail != watcherGatewayTurnsDetail {
		t.Fatalf("event watcher = %+v, want status %q", got.EventWatcher, watcherStatusUnavailable)
	}
	if len(got.Projects) != 1 || len(got.Clusters) != 1 {
		t.Fatalf("projects = %+v, clusters = %+v; want the host project and cluster once each", got.Projects, got.Clusters)
	}
	p, c := got.Projects[0], got.Clusters[0]
	if p.ID != "host-project" || p.Outcome != outcomeUnavailable || p.Remediation != "" {
		t.Fatalf("project = %+v, want host-project, outcome %q and no remediation", p, outcomeUnavailable)
	}
	if len(p.ClusterRows) != 1 || p.ClusterRows[0] != c {
		t.Fatalf("project cluster rows = %+v, want the one cluster row %+v", p.ClusterRows, c)
	}
	if c.Project != "host-project" || c.Name != "host-cluster" || c.Location != "us-central1" || c.Outcome != outcomeUnavailable || c.Remediation != "" {
		t.Fatalf("cluster = %+v, want host-cluster, outcome %q and no remediation", c, outcomeUnavailable)
	}
	want := scopeSummaryCounts{TotalProjects: 1, TotalClusters: 1}
	if got.Summary != want {
		t.Fatalf("summary = %+v, want %+v (no error counts)", got.Summary, want)
	}
	if strings.Contains(rec.Body.String(), outcomeUnreachable) {
		t.Fatalf("the scope says %q: %s", outcomeUnreachable, rec.Body.String())
	}
}

func TestWithGatewayTurnsTheEnvironmentReadsNoAgentAPI(t *testing.T) {
	api, hits := agentAPICounter(t)
	s := newServer(config{HermesURL: api.URL})
	s.door = &consoleDoor{}

	rec := httptest.NewRecorder()
	s.handleEnvironment(rec, httptest.NewRequest(http.MethodGet, "/api/environment", nil))
	var got environmentResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if n := hits.Load(); n != 0 {
		t.Fatalf("agent API requests = %d, want 0 with gateway turns", n)
	}
	if got.Unavailable[unavailableHermesKey] != agentAPIGatewayTurnsDetail {
		t.Fatalf("unavailable = %v, want %q under %q", got.Unavailable, agentAPIGatewayTurnsDetail, unavailableHermesKey)
	}
}

func TestWithGatewayTurnsTheCacheWarmerReadsNoAgentAPI(t *testing.T) {
	api, hits := agentAPICounter(t)
	s := newServer(config{HermesURL: api.URL})
	s.door = &consoleDoor{}
	// The model read follows the channel reads in one warm pass, so when
	// it runs the channel reads are done.
	modelRead := make(chan struct{}, 1)
	s.fetchModel = func(context.Context, string) (modelInfo, error) {
		select {
		case modelRead <- struct{}{}:
		default:
		}
		return modelInfo{}, nil
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go s.warmChannelCaches(ctx)
	select {
	case <-modelRead:
	case <-time.After(10 * time.Second):
		t.Fatal("the warm pass did not reach the model read")
	}
	if n := hits.Load(); n != 0 {
		t.Fatalf("agent API requests = %d, want 0 with gateway turns", n)
	}
}

func TestWithoutGatewayTurnsTheStatusReadsTheAgentAPI(t *testing.T) {
	api, hits := agentAPICounter(t)
	s := newServer(config{HermesURL: api.URL})

	rec := httptest.NewRecorder()
	s.handleStatus(rec, httptest.NewRequest(http.MethodGet, "/api/status", nil))
	var got statusResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if hits.Load() == 0 || !got.Agent.Healthy || got.Door != doorAgentAPI {
		t.Fatalf("status = %+v after %d agent API requests, want a healthy agent read through the agent API", got, hits.Load())
	}
}

func TestThePageShowsTheGatewayTurnsStatesAsNotAvailable(t *testing.T) {
	raw, err := staticFS.ReadFile("static/index.html")
	if err != nil {
		t.Fatal(err)
	}
	page := string(raw)
	for _, want := range []string{
		`} else if (data.door === "gateway") {`,
		`label.innerText = "Gateway turns";`,
		`const isUnavailable = hasWatcher && ew.status === "` + watcherStatusUnavailable + `";`,
	} {
		if !strings.Contains(page, want) {
			t.Errorf("index.html is missing %q", want)
		}
	}
}

func TestTheStartLogNamesWhereTurnsGo(t *testing.T) {
	s := newServer(config{HermesURL: "http://127.0.0.1:8642"})
	if got := s.listeningLogLine(":8080"); !strings.Contains(got, "agent gateway http://127.0.0.1:8642") {
		t.Fatalf("door off: %q, want the agent API address", got)
	}
	s.door = &consoleDoor{}
	got := s.listeningLogLine(":8080")
	if strings.Contains(got, "127.0.0.1") || !strings.Contains(got, "A2A gateway") {
		t.Fatalf("door on: %q, want the A2A gateway and no agent API address", got)
	}
}
