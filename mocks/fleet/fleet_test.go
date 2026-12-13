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
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
)

func startTestProxy(t *testing.T, cfg FleetConfig) (*EgressProxy, *http.Client, *httptest.Server) {
	t.Helper()
	ca, err := newEphemeralCA()
	if err != nil {
		t.Fatal(err)
	}
	store := newConfigStore(cfg)
	farm := newClusterFarm(store)
	gcp := newGCPHandler(store, ca, farm)
	gh := newGitHubHandler(store)
	proxy := newEgressProxy(store, ca, farm, gcp, gh)
	srv := httptest.NewServer(proxy)
	adminSrv := httptest.NewServer(proxy.AdminHandler())
	t.Cleanup(func() {
		_ = proxy.Shutdown(context.Background())
		srv.Close()
		adminSrv.Close()
	})

	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(ca.CertPEM()) {
		t.Fatal("failed to parse CA PEM")
	}
	proxyURL, err := url.Parse(srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	client := &http.Client{
		Transport: &http.Transport{
			Proxy:           http.ProxyURL(proxyURL),
			TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12, RootCAs: pool},
		},
	}
	return proxy, client, adminSrv
}

func TestEgressProxy_ContainerDiscoveryClusterReadsAndFailClosed(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.Clusters = 5
	cfg.NodePoolsPerCluster = 20
	cfg.DeploymentsPerCluster = 42
	cfg.RequireAuthHeader = true
	proxy, client, _ := startTestProxy(t, cfg)

	// 1. Missing bearer token is refused with 401 on protected GCP endpoints.
	resp, err := client.Get("https://container.googleapis.com/v1/projects/mock-fleet-project/locations/-/clusters")
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("missing auth status=%d, want 401", resp.StatusCode)
	}

	// 1b. Token exchange endpoints (OAuth2/STS) succeed without Authorization under --require-auth.
	for _, tokenURL := range []string{"https://oauth2.googleapis.com/token", "https://sts.googleapis.com/v1/token"} {
		respTok, err := client.Post(tokenURL, "application/json", strings.NewReader("{}"))
		if err != nil {
			t.Fatalf("%s error: %v", tokenURL, err)
		}
		_ = respTok.Body.Close()
		if respTok.StatusCode != http.StatusOK {
			t.Fatalf("%s status=%d, want 200", tokenURL, respTok.StatusCode)
		}
	}

	// 1c. GitHub accepts both Bearer and token auth schemes case-insensitively.
	reqGH, _ := http.NewRequest(http.MethodGet, "https://api.github.com/user", nil)
	reqGH.Header.Set("Authorization", "token mock-gh-pat")
	respGH, err := client.Do(reqGH)
	if err != nil {
		t.Fatal(err)
	}
	_ = respGH.Body.Close()
	if respGH.StatusCode != http.StatusOK {
		t.Fatalf("github token auth status=%d, want 200", respGH.StatusCode)
	}

	// 2. Authenticated Container API cluster describe returns DNS endpoint + pool-%d nodePools.
	req, _ := http.NewRequest(http.MethodGet, "https://container.googleapis.com/v1/projects/mock-fleet-project/locations/us-central1/clusters/c-0001", nil)
	req.Header.Set("Authorization", "Bearer mock-token")
	resp, err = client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	rawFull, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("describe status=%d body=%s", resp.StatusCode, string(rawFull))
	}
	var desc map[string]any
	if err := json.Unmarshal(rawFull, &desc); err != nil {
		t.Fatal(err)
	}
	pools, _ := desc["nodePools"].([]any)
	if len(pools) != 20 {
		t.Fatalf("got %d nodePools, want 20", len(pools))
	}
	firstPool, _ := pools[0].(map[string]any)
	if firstPool["name"] != "pool-0" {
		t.Fatalf("first nodePool name=%v, want pool-0 (matching fakeapiserver)", firstPool["name"])
	}

	// 3. Projected ?fields= describe omits nodePools and shrinks response dramatically.
	reqProj, _ := http.NewRequest(http.MethodGet, "https://container.googleapis.com/v1/projects/mock-fleet-project/locations/us-central1/clusters/c-0001?fields=endpoint,masterAuth/clusterCaCertificate,controlPlaneEndpointsConfig", nil)
	reqProj.Header.Set("Authorization", "Bearer mock-token")
	respProj, err := client.Do(reqProj)
	if err != nil {
		t.Fatal(err)
	}
	rawProj, _ := io.ReadAll(respProj.Body)
	_ = respProj.Body.Close()
	if len(rawProj) >= len(rawFull)/4 {
		t.Fatalf("projected describe not smaller: proj=%d full=%d", len(rawProj), len(rawFull))
	}

	// 4. Virtual cluster K8s API ?limit=1 PartialObjectMetadataList works through CONNECT.
	reqK8s, _ := http.NewRequest(http.MethodGet, "https://c-0001.mock-fleet.internal/apis/apps/v1/deployments?limit=1", nil)
	reqK8s.Header.Set("Authorization", "Bearer mock-token")
	reqK8s.Header.Set("Accept", "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1")
	respK8s, err := client.Do(reqK8s)
	if err != nil {
		t.Fatal(err)
	}
	rawK8s, _ := io.ReadAll(respK8s.Body)
	_ = respK8s.Body.Close()
	if respK8s.StatusCode != http.StatusOK {
		t.Fatalf("k8s partial metadata status=%d body=%s", respK8s.StatusCode, string(rawK8s))
	}
	var pml struct {
		Metadata struct {
			RemainingItemCount *int64 `json:"remainingItemCount"`
		} `json:"metadata"`
		Items []any `json:"items"`
	}
	if err := json.Unmarshal(rawK8s, &pml); err != nil {
		t.Fatal(err)
	}
	if len(pml.Items) != 1 || pml.Metadata.RemainingItemCount == nil || *pml.Metadata.RemainingItemCount != 41 {
		t.Fatalf("unexpected deployment count: items=%d rem=%v", len(pml.Items), pml.Metadata.RemainingItemCount)
	}

	// 5. Unmocked external host fails closed with HTTP 502 and increments unmockedRefusals.
	_, err = client.Get("https://example.com/should-fail")
	if err == nil {
		t.Fatal("expected CONNECT to unmocked host to fail")
	}
	if proxy.unmockedRefusals.Load() < 1 {
		t.Fatalf("expected unmockedRefusals >= 1, got %d", proxy.unmockedRefusals.Load())
	}
}

func TestPubSubDriftDetectorCompatibility(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.PubSubBatchBytes = 64 * 1024
	_, client, _ := startTestProxy(t, cfg)

	// GET subscription metadata returns ackDeadlineSeconds.
	respSub, err := client.Get("https://pubsub.googleapis.com/v1/projects/mock-fleet-project/subscriptions/audit-sub")
	if err != nil {
		t.Fatal(err)
	}
	var subMeta map[string]any
	if err := json.NewDecoder(respSub.Body).Decode(&subMeta); err != nil {
		t.Fatal(err)
	}
	_ = respSub.Body.Close()
	if respSub.StatusCode != http.StatusOK || subMeta["ackDeadlineSeconds"] == nil {
		t.Fatalf("subscription get failed: status=%d meta=%v", respSub.StatusCode, subMeta)
	}

	// :pull honors maxMessages and emits k8s.io serviceName + insertId + status.
	respPull, err := client.Post(
		"https://pubsub.googleapis.com/v1/projects/mock-fleet-project/subscriptions/audit-sub:pull",
		"application/json",
		strings.NewReader(`{"maxMessages": 2}`),
	)
	if err != nil {
		t.Fatal(err)
	}
	var pullResp struct {
		ReceivedMessages []struct {
			Message struct {
				Data string `json:"data"`
			} `json:"message"`
		} `json:"receivedMessages"`
	}
	if err := json.NewDecoder(respPull.Body).Decode(&pullResp); err != nil {
		t.Fatal(err)
	}
	_ = respPull.Body.Close()
	if len(pullResp.ReceivedMessages) != 2 {
		t.Fatalf("got %d messages, want 2 (maxMessages)", len(pullResp.ReceivedMessages))
	}
	decoded, err := base64.StdEncoding.DecodeString(pullResp.ReceivedMessages[0].Message.Data)
	if err != nil {
		t.Fatal(err)
	}
	var entry map[string]any
	if err := json.Unmarshal(decoded, &entry); err != nil {
		t.Fatal(err)
	}
	if entry["insertId"] == "" {
		t.Fatal("missing insertId in audit entry")
	}
	protoPayload, _ := entry["protoPayload"].(map[string]any)
	if protoPayload["serviceName"] != "k8s.io" {
		t.Fatalf("protoPayload.serviceName=%v, want k8s.io", protoPayload["serviceName"])
	}

	// :modifyAckDeadline returns 200 OK.
	respMod, err := client.Post(
		"https://pubsub.googleapis.com/v1/projects/mock-fleet-project/subscriptions/audit-sub:modifyAckDeadline",
		"application/json",
		strings.NewReader(`{"ackIds":["ack-1"],"ackDeadlineSeconds":0}`),
	)
	if err != nil {
		t.Fatal(err)
	}
	_ = respMod.Body.Close()
	if respMod.StatusCode != http.StatusOK {
		t.Fatalf("modifyAckDeadline status=%d, want 200", respMod.StatusCode)
	}
}

func TestAdminEndpointsAndValidation(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.Clusters = 2
	_, client, adminSrv := startTestProxy(t, cfg)

	// Warm one virtual cluster handler so inject-events and expire act on it.
	respWarm, err := client.Get("https://c-0001.mock-fleet.internal/version")
	if err != nil {
		t.Fatal(err)
	}
	_ = respWarm.Body.Close()

	// GET /admin/ca.crt returns PEM certificate.
	respCA, err := http.Get(adminSrv.URL + "/admin/ca.crt")
	if err != nil {
		t.Fatal(err)
	}
	rawCA, _ := io.ReadAll(respCA.Body)
	_ = respCA.Body.Close()
	if respCA.StatusCode != http.StatusOK || !strings.Contains(string(rawCA), "BEGIN CERTIFICATE") {
		t.Fatalf("unexpected /admin/ca.crt status=%d", respCA.StatusCode)
	}

	// GET on mutating endpoints is rejected with 405.
	for _, p := range []string{"/admin/expire", "/admin/inject-events"} {
		respGet, err := http.Get(adminSrv.URL + p)
		if err != nil {
			t.Fatal(err)
		}
		_ = respGet.Body.Close()
		if respGet.StatusCode != http.StatusMethodNotAllowed {
			t.Fatalf("GET %s status=%d, want 405", p, respGet.StatusCode)
		}
	}

	// POST /admin/inject-events honors JSON per_cluster body.
	respInj, err := http.Post(adminSrv.URL+"/admin/inject-events", "application/json", bytes.NewReader([]byte(`{"per_cluster": 4}`)))
	if err != nil {
		t.Fatal(err)
	}
	var injBody map[string]int
	_ = json.NewDecoder(respInj.Body).Decode(&injBody)
	_ = respInj.Body.Close()
	if respInj.StatusCode != http.StatusOK || injBody["events_injected"] != 4 {
		t.Fatalf("inject-events status=%d body=%v, want events_injected=4", respInj.StatusCode, injBody)
	}

	// POST /admin/config rejects unknown fields and bad passthrough URLs.
	for _, bad := range []string{`{"unknown_field": 1}`, `{"github_upstream_passthrough": "ftp://bad"}`} {
		respBad, err := http.Post(adminSrv.URL+"/admin/config", "application/json", strings.NewReader(bad))
		if err != nil {
			t.Fatal(err)
		}
		_ = respBad.Body.Close()
		if respBad.StatusCode != http.StatusBadRequest {
			t.Fatalf("POST /admin/config %s status=%d, want 400", bad, respBad.StatusCode)
		}
	}
}

func TestGitHubHandler_MixedIssuesPRsAndPagination(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.GitHubOpenIssuesPerRepo = 5
	cfg.GitHubClosedIssuesPerRepo = 0
	cfg.GitHubClosedPRsPerRepo = 1100
	cfg.GitHubOpenPRsPerRepo = 20
	_, client, _ := startTestProxy(t, cfg)

	// Verify /issues returns PRs first in created desc order with Link header matching r.Host.
	resp, err := client.Get("https://github.mock-fleet.internal/api/v3/repos/mock-org/repo-0001/issues?state=all&per_page=100&page=1")
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("github issues status=%d", resp.StatusCode)
	}
	link := resp.Header.Get("Link")
	if !strings.Contains(link, `rel="next"`) || !strings.Contains(link, "https://github.mock-fleet.internal/") {
		t.Fatalf("expected Link rel=next preserving host, got %q", link)
	}
	var items []map[string]any
	if err := json.Unmarshal(raw, &items); err != nil {
		t.Fatal(err)
	}
	if len(items) != 100 {
		t.Fatalf("got %d items, want 100", len(items))
	}
	if _, isPR := items[0]["pull_request"]; !isPR {
		t.Fatal("expected newest item in mixed /issues endpoint to be a PR")
	}

	// GraphQL whoami endpoint works for GHES hosts.
	respGQL, err := client.Post(
		"https://github.mock-fleet.internal/api/graphql",
		"application/json",
		strings.NewReader(`{"query":"{ viewer { login } }"}`),
	)
	if err != nil {
		t.Fatal(err)
	}
	var gqlBody map[string]any
	_ = json.NewDecoder(respGQL.Body).Decode(&gqlBody)
	_ = respGQL.Body.Close()
	if respGQL.StatusCode != http.StatusOK || gqlBody["data"] == nil {
		t.Fatalf("graphql whoami failed: status=%d body=%v", respGQL.StatusCode, gqlBody)
	}

	// /pulls honors head/base filters and emits head.repo.full_name + closed_at.
	respPull, err := client.Get("https://api.github.com/repos/mock-org/repo-0001/pulls?state=all&head=mock-org:fix/finding-00010&base=main")
	if err != nil {
		t.Fatal(err)
	}
	var filteredPulls []map[string]any
	_ = json.NewDecoder(respPull.Body).Decode(&filteredPulls)
	_ = respPull.Body.Close()
	if len(filteredPulls) != 1 || filteredPulls[0]["closed_at"] == nil {
		t.Fatalf("expected 1 closed PR for head filter with closed_at, got %d (%v)", len(filteredPulls), filteredPulls)
	}
	headObj, _ := filteredPulls[0]["head"].(map[string]any)
	repoObj, _ := headObj["repo"].(map[string]any)
	if repoObj["full_name"] != "mock-org/repo-0001" {
		t.Fatalf("head.repo.full_name=%v, want mock-org/repo-0001", repoObj["full_name"])
	}

	// /search/issues honors is:merged and sets incomplete_results=false past 1,000 matches.
	respSearch, err := client.Get("https://api.github.com/search/issues?q=repo:mock-org/repo-0001+is:pr+is:merged")
	if err != nil {
		t.Fatal(err)
	}
	var searchBody map[string]any
	_ = json.NewDecoder(respSearch.Body).Decode(&searchBody)
	_ = respSearch.Body.Close()
	if searchBody["incomplete_results"] != false {
		t.Fatalf("incomplete_results=%v, want false", searchBody["incomplete_results"])
	}
	searchItems, _ := searchBody["items"].([]any)
	if len(searchItems) == 0 {
		t.Fatalf("expected merged PR search results")
	}
	firstItem, _ := searchItems[0].(map[string]any)
	if closedAt, _ := firstItem["closed_at"].(string); closedAt == "" {
		t.Fatalf("expected non-empty closed_at on merged PR search hit, got %v", firstItem["closed_at"])
	}

	// /pulls/{num}/commits returns commits for ReadingsSweep.
	closedPRNum := cfg.GitHubOpenIssuesPerRepo + cfg.GitHubClosedIssuesPerRepo + 1
	respCommits, err := client.Get(fmt.Sprintf("https://api.github.com/repos/mock-org/repo-0001/pulls/%d/commits", closedPRNum))
	if err != nil {
		t.Fatal(err)
	}
	var commits []map[string]any
	_ = json.NewDecoder(respCommits.Body).Decode(&commits)
	_ = respCommits.Body.Close()
	if respCommits.StatusCode != http.StatusOK || len(commits) != 1 || commits[0]["sha"] == "" {
		t.Fatalf("pulls/%d/commits status=%d body=%v", closedPRNum, respCommits.StatusCode, commits)
	}

	// /issues/{num}/events returns a closed event with actor for closed PRs.
	respEvents, err := client.Get(fmt.Sprintf("https://api.github.com/repos/mock-org/repo-0001/issues/%d/events", closedPRNum))
	if err != nil {
		t.Fatal(err)
	}
	var issueEvents []map[string]any
	_ = json.NewDecoder(respEvents.Body).Decode(&issueEvents)
	_ = respEvents.Body.Close()
	if respEvents.StatusCode != http.StatusOK || len(issueEvents) != 1 || issueEvents[0]["event"] != githubEventClosed {
		t.Fatalf("issues/%d/events status=%d body=%v", closedPRNum, respEvents.StatusCode, issueEvents)
	}

	// Accept: application/vnd.github.v3.diff includes +++ b/<path> header for decision_memory.py.
	diffReq, err := http.NewRequest(http.MethodGet, fmt.Sprintf("https://api.github.com/repos/mock-org/repo-0001/pulls/%d", closedPRNum), nil)
	if err != nil {
		t.Fatal(err)
	}
	diffReq.Header.Set("Accept", githubDiffMediaType)
	respDiff, err := client.Do(diffReq)
	if err != nil {
		t.Fatal(err)
	}
	diffBytes, _ := io.ReadAll(respDiff.Body)
	_ = respDiff.Body.Close()
	if respDiff.StatusCode != http.StatusOK || !strings.Contains(string(diffBytes), "+++ b/") {
		t.Fatalf("diff status=%d missing +++ b/ header: %s", respDiff.StatusCode, string(diffBytes))
	}

	// /search/issues honours label:, -label:, author:, and rejects unsupported qualifiers with 422.
	respLabel, err := client.Get(`https://api.github.com/search/issues?q=repo:mock-org/repo-0001+is:open+label:%22agent:audit%22+-label:%22audit:remediation%22`)
	if err != nil {
		t.Fatal(err)
	}
	var labelBody map[string]any
	_ = json.NewDecoder(respLabel.Body).Decode(&labelBody)
	_ = respLabel.Body.Close()
	if total, _ := labelBody["total_count"].(float64); total != 1 {
		t.Fatalf("label/-label search total_count=%v, want 1", labelBody["total_count"])
	}

	respForeign, err := client.Get("https://api.github.com/search/issues?q=repo:mock-org/repo-0001+is:pr+author:other-user")
	if err != nil {
		t.Fatal(err)
	}
	var foreignBody map[string]any
	_ = json.NewDecoder(respForeign.Body).Decode(&foreignBody)
	_ = respForeign.Body.Close()
	if total, _ := foreignBody["total_count"].(float64); total != 0 {
		t.Fatalf("foreign author search total_count=%v, want 0", foreignBody["total_count"])
	}

	respBadQual, err := client.Get("https://api.github.com/search/issues?q=repo:mock-org/repo-0001+milestone:v1")
	if err != nil {
		t.Fatal(err)
	}
	_ = respBadQual.Body.Close()
	if respBadQual.StatusCode != http.StatusUnprocessableEntity {
		t.Fatalf("unsupported qualifier status=%d, want 422", respBadQual.StatusCode)
	}
}

func TestApplyFieldProjectionNestedAndMultipleSelectors(t *testing.T) {
	cluster := map[string]any{
		"name":      "c-0001",
		"location":  "us-central1",
		"status":    "RUNNING",
		"nodePools": []any{},
		"endpoint":  "10.0.0.1",
	}

	nested := applyFieldProjection(cluster, "clusters(name,nodePools(name,location,status))")
	if _, ok := nested["name"]; !ok {
		t.Fatalf("nested projection missing name: %v", nested)
	}
	if _, ok := nested["nodePools"]; !ok {
		t.Fatalf("nested projection missing nodePools: %v", nested)
	}
	if _, leaked := nested["location"]; leaked {
		t.Fatalf("nested projection leaked top-level location: %v", nested)
	}
	if _, leaked := nested["status"]; leaked {
		t.Fatalf("nested projection leaked top-level status: %v", nested)
	}

	combined := applyFieldProjection(cluster, "clusters/name,clusters(location)")
	if _, ok := combined["name"]; !ok {
		t.Fatalf("combined projection dropped clusters/name: %v", combined)
	}
	if _, ok := combined["location"]; !ok {
		t.Fatalf("combined projection dropped clusters(location): %v", combined)
	}
	if len(combined) != 2 {
		t.Fatalf("combined projection unexpected keys: %v", combined)
	}
}
