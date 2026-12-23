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
	return startTestProxyOn(t, newConfigStore(cfg))
}

// startTestProxyOn starts the proxy on a store the caller built, for a test
// that sets process policy on it first.
func startTestProxyOn(t *testing.T, store *ConfigStore) (*EgressProxy, *http.Client, *httptest.Server) {
	t.Helper()
	ca, err := newEphemeralCA()
	if err != nil {
		t.Fatal(err)
	}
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
	if respProj.StatusCode != http.StatusOK {
		t.Fatalf("projected describe status=%d body=%s", respProj.StatusCode, string(rawProj))
	}
	if len(rawProj) >= len(rawFull)/4 {
		t.Fatalf("projected describe not smaller: proj=%d full=%d", len(rawProj), len(rawFull))
	}
	var projDesc map[string]any
	if err := json.Unmarshal(rawProj, &projDesc); err != nil {
		t.Fatal(err)
	}
	if ep, _ := projDesc["endpoint"].(string); ep == "" || projDesc["masterAuth"] == nil || projDesc["controlPlaneEndpointsConfig"] == nil || projDesc["nodePools"] != nil {
		t.Fatalf("projected describe fields mismatch: %v", projDesc)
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
	if respPull.StatusCode != http.StatusOK {
		t.Fatalf("pull status=%d, want 200", respPull.StatusCode)
	}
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
	if insertID, _ := entry["insertId"].(string); insertID == "" {
		t.Fatal("missing insertId in audit entry")
	}
	protoPayload, _ := entry["protoPayload"].(map[string]any)
	if protoPayload["status"] == nil {
		t.Fatal("missing protoPayload.status in audit entry")
	}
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

	// POST /admin/config rejects unknown fields.
	for _, bad := range []string{`{"unknown_field": 1}`} {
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

	// /search/issues honors is:merged and reports complete results.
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
	var firstSHA string
	if len(commits) == 1 {
		firstSHA, _ = commits[0]["sha"].(string)
	}
	if respCommits.StatusCode != http.StatusOK || firstSHA == "" {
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
	respLabel, err := client.Get(`https://api.github.com/search/issues?q=repo:mock-org/repo-0001+is:open+label:%22audit:compliance-audit%22+-label:%22audit:remediation%22`)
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
	decodeErr := json.NewDecoder(respForeign.Body).Decode(&foreignBody)
	_ = respForeign.Body.Close()
	if decodeErr != nil || respForeign.StatusCode != http.StatusOK {
		t.Fatalf("foreign author search status=%d decode error=%v, want 200 and a JSON body", respForeign.StatusCode, decodeErr)
	}
	if total, ok := foreignBody["total_count"].(float64); !ok || total != 0 {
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

func TestValidateFleetConfigBoundsAndAdminReset(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.Clusters = 2
	proxy, client, adminSrv := startTestProxy(t, cfg)

	// Invalid configs (negative counts, out-of-range noise ratio) are rejected with 400.
	badPayloads := []string{
		`{"clusters": -1}`,
		`{"pods_per_cluster": -5}`,
		`{"throttle_every_n": -1}`,
		`{"pubsub_node_lease_ratio": -0.1}`,
		`{"pubsub_node_lease_ratio": 1.5}`,
	}
	for _, payload := range badPayloads {
		resp, err := http.Post(adminSrv.URL+"/admin/config", "application/json", strings.NewReader(payload))
		if err != nil {
			t.Fatalf("POST /admin/config %s error: %v", payload, err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusBadRequest {
			t.Fatalf("POST /admin/config %s status=%d, want 400", payload, resp.StatusCode)
		}
	}

	// Trigger an unmocked egress refusal, then apply chaos, then switch back to a clean profile.
	_, _ = client.Get("https://example.com/probe")
	if proxy.unmockedRefusals.Load() < 1 {
		t.Fatalf("expected unmockedRefusals >= 1 after probe")
	}

	respChaos, err := http.Post(adminSrv.URL+"/admin/config", "application/json", strings.NewReader(`{"clusters": 3, "throttle_every_n": 15, "retry_after_seconds": 1, "describe_delay_ms": 10}`))
	if err != nil {
		t.Fatal(err)
	}
	_ = respChaos.Body.Close()
	if respChaos.StatusCode != http.StatusOK {
		t.Fatalf("chaos POST /admin/config status=%d, want 200", respChaos.StatusCode)
	}

	respClean, err := http.Post(adminSrv.URL+"/admin/config", "application/json", strings.NewReader(`{"clusters": 4}`))
	if err != nil {
		t.Fatal(err)
	}
	var applied FleetConfig
	if err := json.NewDecoder(respClean.Body).Decode(&applied); err != nil {
		t.Fatal(err)
	}
	_ = respClean.Body.Close()
	if respClean.StatusCode != http.StatusOK {
		t.Fatalf("clean POST /admin/config status=%d, want 200", respClean.StatusCode)
	}
	if applied.Clusters != 4 || applied.ThrottleEveryN != 0 || applied.RetryAfterSeconds != defaultRetryAfterSeconds || applied.DescribeDelayMS != 0 {
		t.Fatalf("clean profile did not reset chaos/fault flags: %+v", applied)
	}
	if proxy.unmockedRefusals.Load() != 0 {
		t.Fatalf("POST /admin/config did not reset unmockedRefusals: got %d", proxy.unmockedRefusals.Load())
	}
}

func TestServeContainerPathAndCanonicalNameValidation(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.Clusters = 3
	_, client, _ := startTestProxy(t, cfg)

	badURLs := []string{
		"https://container.googleapis.com/v1/projects/mock-fleet-project/anything/us-central1/clusters",
		"https://container.googleapis.com/v1/projects/mock-fleet-project/locations/us-central1/clusters/c-1",
		"https://container.googleapis.com/v1/projects/mock-fleet-project/locations/us-central1/clusters/c-+1",
		"https://container.googleapis.com/v1/projects/mock-fleet-project/locations/us-central1/clusters/c-0001.mock-fleet.internal",
		"https://container.googleapis.com/v1/projects/mock-fleet-project/locations/us-central1/clusters/c-1/nodePools",
	}
	for _, u := range badURLs {
		resp, err := client.Get(u)
		if err != nil {
			t.Fatalf("GET %s error: %v", u, err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusNotFound {
			t.Fatalf("GET %s status=%d, want 404", u, resp.StatusCode)
		}
	}

	respZone, err := client.Get("https://container.googleapis.com/v1/projects/mock-fleet-project/zones/us-central1/clusters/c-0001")
	if err != nil {
		t.Fatal(err)
	}
	_ = respZone.Body.Close()
	if respZone.StatusCode != http.StatusOK {
		t.Fatalf("GET zones/.../c-0001 status=%d, want 200", respZone.StatusCode)
	}
}

func TestPubSubDriftSpreadsAcrossClustersAndExistsOnAPIServer(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.Clusters = 10
	cfg.NamespacesPerCluster = 4
	cfg.DeploymentsPerCluster = 12
	cfg.PubSubNoiseRatio = 0.99
	cfg.PubSubBatchBytes = 512 * 1024
	_, client, _ := startTestProxy(t, cfg)

	clustersSeen := map[string]bool{}
	resourcesSeen := map[string]bool{}
	for batch := 0; batch < 3; batch++ {
		resp, err := client.Post(
			"https://pubsub.googleapis.com/v1/projects/mock-fleet-project/subscriptions/audit-sub:pull",
			"application/json",
			strings.NewReader(`{"maxMessages": 100}`),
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
		if err := json.NewDecoder(resp.Body).Decode(&pullResp); err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
		for _, m := range pullResp.ReceivedMessages {
			raw, err := base64.StdEncoding.DecodeString(m.Message.Data)
			if err != nil {
				t.Fatal(err)
			}
			var entry map[string]any
			if err := json.Unmarshal(raw, &entry); err != nil {
				t.Fatal(err)
			}
			pp, _ := entry["protoPayload"].(map[string]any)
			if pp["methodName"] != "io.k8s.apps.v1.deployments.patch" {
				continue
			}
			resObj, _ := entry["resource"].(map[string]any)
			labels, _ := resObj["labels"].(map[string]any)
			cluster, _ := labels["cluster_name"].(string)
			resName, _ := pp["resourceName"].(string)
			clustersSeen[cluster] = true
			resourcesSeen[resName] = true

			// Verify the referenced Deployment exists in its exact namespace on the virtual cluster.
			k8sURL := fmt.Sprintf("https://%s.mock-fleet.internal/apis/%s", cluster, resName)
			k8sResp, err := client.Get(k8sURL)
			if err != nil {
				t.Fatalf("GET %s error: %v", k8sURL, err)
			}
			_ = k8sResp.Body.Close()
			if k8sResp.StatusCode != http.StatusOK {
				t.Fatalf("GET %s status=%d, want 200", k8sURL, k8sResp.StatusCode)
			}
		}
	}
	if len(clustersSeen) < 3 {
		t.Fatalf("expected drift records to spread across >=3 clusters, got %v", clustersSeen)
	}
	if len(resourcesSeen) < 3 {
		t.Fatalf("expected drift records to spread across >=3 deployments, got %v", resourcesSeen)
	}
}

func TestGitHubSearchParserLabelsAndZeroOpenIssues(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.GitHubOpenIssuesPerRepo = 3
	cfg.GitHubClosedIssuesPerRepo = 2
	cfg.GitHubClosedPRsPerRepo = 4
	cfg.GitHubOpenPRsPerRepo = 2
	_, client, _ := startTestProxy(t, cfg)

	// 1. Quoted free-text phrase containing ':' must not return 422.
	respQuoted, err := client.Get("https://api.github.com/search/issues?q=" + url.QueryEscape(`repo:mock-org/repo-0001 "audit-findings-all:[]"`))
	if err != nil {
		t.Fatal(err)
	}
	var quotedBody map[string]any
	_ = json.NewDecoder(respQuoted.Body).Decode(&quotedBody)
	_ = respQuoted.Body.Close()
	if respQuoted.StatusCode != http.StatusOK || quotedBody["total_count"] != float64(1) {
		t.Fatalf("quoted colon phrase status=%d body=%v, want 200 total_count=1", respQuoted.StatusCode, quotedBody)
	}

	// 2. Negated -type:pr and -state:open filter properly.
	respNeg, err := client.Get("https://api.github.com/search/issues?q=" + url.QueryEscape("repo:mock-org/repo-0001 -type:pr -state:open"))
	if err != nil {
		t.Fatal(err)
	}
	var negBody map[string]any
	_ = json.NewDecoder(respNeg.Body).Decode(&negBody)
	_ = respNeg.Body.Close()
	if respNeg.StatusCode != http.StatusOK || negBody["total_count"] != float64(2) {
		t.Fatalf("-type:pr -state:open status=%d total_count=%v, want 2 closed issues", respNeg.StatusCode, negBody["total_count"])
	}

	// 3. Repeated positive author: (OR) and case-insensitive label/author matching.
	respCase, err := client.Get("https://api.github.com/search/issues?q=" + url.QueryEscape(`repo:mock-org/repo-0001 author:other-user author:KUBE-AGENTS-BOT label:"AUDIT:COMPLIANCE-AUDIT" -label:"AUDIT:REMEDIATION"`))
	if err != nil {
		t.Fatal(err)
	}
	var caseBody map[string]any
	_ = json.NewDecoder(respCase.Body).Decode(&caseBody)
	_ = respCase.Body.Close()
	if respCase.StatusCode != http.StatusOK || caseBody["total_count"] != float64(1) {
		t.Fatalf("repeated author + case-insensitive label status=%d total_count=%v, want 1", respCase.StatusCode, caseBody["total_count"])
	}

	// 4. Label endpoints: GET single, 404 missing, PATCH single, POST single.
	respLabelGet, err := client.Get("https://api.github.com/repos/mock-org/repo-0001/labels/agent:audit")
	if err != nil {
		t.Fatal(err)
	}
	var singleLabel map[string]any
	if err := json.NewDecoder(respLabelGet.Body).Decode(&singleLabel); err != nil {
		t.Fatalf("GET /labels/agent:audit did not decode as JSON object: %v", err)
	}
	_ = respLabelGet.Body.Close()
	if respLabelGet.StatusCode != http.StatusOK || singleLabel["name"] != githubAuditLabel {
		t.Fatalf("GET /labels/agent:audit status=%d body=%v", respLabelGet.StatusCode, singleLabel)
	}

	respLabelMissing, err := client.Get("https://api.github.com/repos/mock-org/repo-0001/labels/does-not-exist")
	if err != nil {
		t.Fatal(err)
	}
	_ = respLabelMissing.Body.Close()
	if respLabelMissing.StatusCode != http.StatusNotFound {
		t.Fatalf("GET missing label status=%d, want 404", respLabelMissing.StatusCode)
	}

	patchReq, _ := http.NewRequest(http.MethodPatch, "https://api.github.com/repos/mock-org/repo-0001/labels/agent:audit", strings.NewReader(`{"color":"00ff00","description":"updated"}`))
	respPatch, err := client.Do(patchReq)
	if err != nil {
		t.Fatal(err)
	}
	var patchedLabel map[string]any
	if err := json.NewDecoder(respPatch.Body).Decode(&patchedLabel); err != nil {
		t.Fatalf("PATCH /labels/agent:audit did not decode as JSON object: %v", err)
	}
	_ = respPatch.Body.Close()
	if respPatch.StatusCode != http.StatusOK || patchedLabel["color"] != "00ff00" {
		t.Fatalf("PATCH label status=%d body=%v", respPatch.StatusCode, patchedLabel)
	}

	respPost, err := client.Post("https://api.github.com/repos/mock-org/repo-0001/labels", "application/json", strings.NewReader(`{"name":"custom:label","color":"123456"}`))
	if err != nil {
		t.Fatal(err)
	}
	var createdLabel map[string]any
	if err := json.NewDecoder(respPost.Body).Decode(&createdLabel); err != nil {
		t.Fatalf("POST /labels did not decode as JSON object: %v", err)
	}
	_ = respPost.Body.Close()
	if respPost.StatusCode != http.StatusCreated || createdLabel["name"] != "custom:label" {
		t.Fatalf("POST /labels status=%d body=%v", respPost.StatusCode, createdLabel)
	}

	// 5. With GitHubOpenIssuesPerRepo == 0, item #1 is a closed issue (not the ledger) and gets 1 comment.
	cfgZero := defaultFleetConfig()
	cfgZero.GitHubOpenIssuesPerRepo = 0
	cfgZero.GitHubClosedIssuesPerRepo = 2
	cfgZero.GitHubCommentsPerLedger = 50
	_, clientZero, _ := startTestProxy(t, cfgZero)
	respItem1, err := clientZero.Get("https://api.github.com/repos/mock-org/repo-0001/issues/1")
	if err != nil {
		t.Fatal(err)
	}
	var item1 map[string]any
	_ = json.NewDecoder(respItem1.Body).Decode(&item1)
	_ = respItem1.Body.Close()
	if item1["comments"] != float64(1) {
		t.Fatalf("item #1 with openIssues=0 got comments=%v, want 1", item1["comments"])
	}
}

func TestAHostClusterIsDescribedVerbatimAndLeftOutOfTheList(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.Clusters = 2
	cfg.HostClusters = map[string]map[string]any{
		"install-host": {"name": "install-host", "endpoint": "203.0.113.7", "status": "RUNNING"},
	}
	store := newConfigStore(cfg)
	ca, err := newEphemeralCA()
	if err != nil {
		t.Fatal(err)
	}
	handler := newGCPHandler(store, ca, newClusterFarm(store))
	base := "https://container.googleapis.com/v1/projects/p/locations/" + cfg.Location + "/clusters"

	get := httptest.NewRecorder()
	handler.ServeContainer(get, httptest.NewRequest(http.MethodGet, base+"/install-host?fields=endpoint", nil))
	if get.Code != http.StatusOK || !strings.Contains(get.Body.String(), "203.0.113.7") || strings.Contains(get.Body.String(), "RUNNING") {
		t.Fatalf("host cluster get = %d %s", get.Code, get.Body.String())
	}
	// The real cluster has its own region or zone, which need not be the
	// one the mock generates its fleet in.
	for _, location := range []string{"europe-west1", "us-central1-a"} {
		elsewhere := httptest.NewRecorder()
		handler.ServeContainer(elsewhere, httptest.NewRequest(http.MethodGet, "https://container.googleapis.com/v1/projects/p/locations/"+location+"/clusters/install-host", nil))
		if elsewhere.Code != http.StatusOK {
			t.Errorf("host cluster get at %s = %d, want 200", location, elsewhere.Code)
		}
		generated := httptest.NewRecorder()
		handler.ServeContainer(generated, httptest.NewRequest(http.MethodGet, "https://container.googleapis.com/v1/projects/p/locations/"+location+"/clusters/"+clusterName(1), nil))
		if generated.Code != http.StatusNotFound {
			t.Errorf("generated cluster get at %s = %d, want 404", location, generated.Code)
		}
	}
	list := httptest.NewRecorder()
	handler.ServeContainer(list, httptest.NewRequest(http.MethodGet, base, nil))
	if strings.Contains(list.Body.String(), "install-host") {
		t.Fatalf("the list names the host cluster: %s", list.Body.String())
	}
}
