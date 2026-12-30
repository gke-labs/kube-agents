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
	"bufio"
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"testing"
	"time"
)

const (
	githubUserURL   = "https://api.github.com/user"
	githubIssuesURL = "https://api.github.com/repos/mock-org/repo-0001/issues"
	pubsubPullURL   = "https://pubsub.googleapis.com/v1/projects/mock-fleet-project/subscriptions/audit-sub:pull"
	jsonContentType = "application/json"
	nodesURL        = "https://c-0001.mock-fleet.internal/api/v1/nodes"
	// watchDeadline bounds the watch test: a stream that an expire does not
	// end would otherwise hold the test for good.
	watchDeadline = 10 * time.Second
)

func status(t *testing.T, resp *http.Response, err error) int {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	return resp.StatusCode
}

// --require-auth is process policy: a config applied through the admin API,
// which is read over the defaults, does not turn it off.
func TestAdminConfig_KeepsThePinnedAuthRequirement(t *testing.T) {
	store := newConfigStore(defaultFleetConfig())
	store.PinRequireAuth()
	_, client, adminSrv := startTestProxyOn(t, store)

	resp, err := client.Get(githubUserURL)
	if got := status(t, resp, err); got != http.StatusUnauthorized {
		t.Fatalf("before a config is applied: status %d, want 401", got)
	}
	applied, err := http.Post(adminSrv.URL+adminConfigPath, jsonContentType, strings.NewReader(`{"clusters": 4, "require_auth_header": false}`))
	if err != nil {
		t.Fatal(err)
	}
	var cfg FleetConfig
	if err := json.NewDecoder(applied.Body).Decode(&cfg); err != nil {
		t.Fatal(err)
	}
	_ = applied.Body.Close()
	if applied.StatusCode != http.StatusOK || cfg.Clusters != 4 || !cfg.RequireAuthHeader {
		t.Fatalf("applied config: status %d, %+v; want 200, 4 clusters and the auth requirement kept", applied.StatusCode, cfg)
	}
	resp, err = client.Get(githubUserURL)
	if got := status(t, resp, err); got != http.StatusUnauthorized {
		t.Fatalf("after a config is applied: status %d, want 401", got)
	}
}

// Without the flag the requirement is the profile's to set and to clear.
func TestAdminConfig_AnUnpinnedAuthRequirementFollowsTheProfile(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.RequireAuthHeader = true
	_, client, adminSrv := startTestProxy(t, cfg)
	resp, err := http.Post(adminSrv.URL+adminConfigPath, jsonContentType, strings.NewReader(`{"clusters": 4}`))
	if got := status(t, resp, err); got != http.StatusOK {
		t.Fatalf("applying a config: status %d", got)
	}
	resp, err = client.Get(githubUserURL)
	if got := status(t, resp, err); got != http.StatusOK {
		t.Fatalf("after a profile that does not ask for auth: status %d, want 200", got)
	}
}

// The metadata server serves the paths the harness reads and answers 404 for
// any other, on the admin port as on the metadata host. It is read-only and
// refuses a request without the flavor header.
func TestMetadata_ServesKnownPathsAndRefusesTheRest(t *testing.T) {
	_, _, adminSrv := startTestProxy(t, defaultFleetConfig())
	send := func(method, path, flavor string) (int, string) {
		t.Helper()
		req, err := http.NewRequest(method, adminSrv.URL+path, nil)
		if err != nil {
			t.Fatal(err)
		}
		if flavor != "" {
			req.Header.Set(metadataFlavorHeader, flavor)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = resp.Body.Close() }()
		body, err := io.ReadAll(resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		return resp.StatusCode, string(body)
	}
	get := func(path string) (int, string) {
		t.Helper()
		return send(http.MethodGet, path, metadataFlavorValue)
	}
	if code, _ := send(http.MethodGet, metadataTokenPath, ""); code != http.StatusForbidden {
		t.Errorf("token without the flavor header: status %d, want 403", code)
	}
	if code, _ := send(http.MethodGet, metadataTokenPath, "Other"); code != http.StatusForbidden {
		t.Errorf("token with another flavor: status %d, want 403", code)
	}
	for _, method := range []string{http.MethodPost, http.MethodPut, http.MethodDelete} {
		if code, _ := send(method, metadataTokenPath, metadataFlavorValue); code != http.StatusMethodNotAllowed {
			t.Errorf("%s token: status %d, want 405", method, code)
		}
	}
	if code, body := get(metadataTokenPath); code != http.StatusOK || !strings.Contains(body, syntheticBearerValue) {
		t.Errorf("token: status %d, body %q", code, body)
	}
	if code, body := get(metadataEmailPath); code != http.StatusOK || body != metadataAccountEmail {
		t.Errorf("email: status %d, body %q", code, body)
	}
	if code, body := get(metadataProjectPath); code != http.StatusOK || body != defaultFleetConfig().ProjectID {
		t.Errorf("project: status %d, body %q", code, body)
	}
	for _, path := range []string{
		metadataPrefix + "instance/service-accounts/default/identity?audience=x",
		metadataPrefix + "instance/zone",
		metadataPrefix + "instance/service-accounts/default/?recursive=true",
	} {
		if code, body := get(path); code != http.StatusNotFound {
			t.Errorf("%s: status %d, body %q; want 404", path, code, body)
		}
	}
}

// A write the stub does not model is refused. Labels, which it does model,
// still take a write.
func TestGitHub_RefusesWritesItDoesNotModel(t *testing.T) {
	_, client, _ := startTestProxy(t, defaultFleetConfig())
	send := func(method, url, body string) int {
		t.Helper()
		req, err := http.NewRequest(method, url, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		resp, err := client.Do(req)
		return status(t, resp, err)
	}
	repo := strings.TrimSuffix(githubIssuesURL, "/issues")
	for what, r := range map[string][2]string{
		"opening an issue":        {http.MethodPost, repo + "/issues"},
		"opening a pull request":  {http.MethodPost, repo + "/pulls"},
		"commenting on an issue":  {http.MethodPost, repo + "/issues/1/comments"},
		"editing an issue":        {http.MethodPatch, repo + "/issues/1"},
		"deleting a pull request": {http.MethodDelete, repo + "/pulls/1"},
	} {
		if got := send(r[0], r[1], `{}`); got != http.StatusMethodNotAllowed {
			t.Errorf("%s (%s %s): status %d, want 405", what, r[0], r[1], got)
		}
	}
	if got := send(http.MethodGet, repo+"/issues", ""); got != http.StatusOK {
		t.Errorf("listing issues: status %d, want 200", got)
	}
	if got := send(http.MethodPost, repo+"/labels", `{"name": "triage", "color": "ededed"}`); got == http.StatusMethodNotAllowed {
		t.Errorf("creating a label: status %d; labels take a write", got)
	}
}

type pulled struct {
	ReceivedMessages *[]struct {
		Message struct {
			Data string `json:"data"`
		} `json:"message"`
	} `json:"receivedMessages"`
}

func pull(t *testing.T, client *http.Client) pulled {
	t.Helper()
	resp, err := client.Post(pubsubPullURL, jsonContentType, strings.NewReader(`{"maxMessages": 50}`))
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = resp.Body.Close() }()
	var out pulled
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		t.Fatal(err)
	}
	return out
}

// A store built in code can hold a namespace count of zero, which the API
// server reads as its own default (a profile cannot: the validator refuses
// it). Every Deployment a drift record names is still one its cluster serves.
func TestPubSubDrift_NamesServedDeploymentsWhenNamespacesDefault(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.Clusters = 3
	cfg.NamespacesPerCluster = 0
	cfg.DeploymentsPerCluster = 40
	cfg.PubSubNoiseRatio = 0
	_, client, _ := startTestProxy(t, cfg)

	out := pull(t, client)
	if out.ReceivedMessages == nil || len(*out.ReceivedMessages) == 0 {
		t.Fatal("the pull returned no messages")
	}
	for _, m := range *out.ReceivedMessages {
		raw, err := base64.StdEncoding.DecodeString(m.Message.Data)
		if err != nil {
			t.Fatal(err)
		}
		var entry struct {
			ProtoPayload struct {
				ResourceName string `json:"resourceName"`
			} `json:"protoPayload"`
			Resource struct {
				Labels struct {
					ClusterName string `json:"cluster_name"`
				} `json:"labels"`
			} `json:"resource"`
		}
		if err := json.Unmarshal(raw, &entry); err != nil {
			t.Fatal(err)
		}
		url := "https://" + entry.Resource.Labels.ClusterName + ".mock-fleet.internal/apis/" + entry.ProtoPayload.ResourceName
		resp, err := client.Get(url)
		if got := status(t, resp, err); got != http.StatusOK {
			t.Fatalf("%s: status %d; the record names a Deployment its cluster does not serve", url, got)
		}
	}
}

// A batch too small for one message is an empty list, never a null.
func TestPubSubPull_ATinyBatchIsAnEmptyList(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.PubSubBatchBytes = 1
	_, client, _ := startTestProxy(t, cfg)
	out := pull(t, client)
	if out.ReceivedMessages == nil {
		t.Fatal("receivedMessages is null or absent, want an empty list")
	}
	if n := len(*out.ReceivedMessages); n != 0 {
		t.Errorf("%d messages in a one-byte batch", n)
	}
}

// --profile reads a JSON FleetConfig over the defaults, and refuses a file it
// cannot read, a key it does not know and a value out of range.
func TestLoadFleetConfig_ReadsAProfileOverTheDefaults(t *testing.T) {
	dir := t.TempDir()
	write := func(name, body string) string {
		t.Helper()
		path := filepath.Join(dir, name)
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		return path
	}
	defaults := defaultFleetConfig()

	if cfg, err := loadFleetConfig(""); err != nil || !reflect.DeepEqual(cfg, defaults) {
		t.Errorf("no profile: %+v, %v; want the defaults", cfg, err)
	}
	cfg, err := loadFleetConfig(write("ok.json", `{"clusters": 60, "nodes_per_cluster": 50}`))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Clusters != 60 || cfg.NodesPerCluster != 50 || cfg.PodsPerCluster != defaults.PodsPerCluster {
		t.Errorf("profile: %+v; want 60 clusters, 50 nodes, and the default pods", cfg)
	}
	for what, path := range map[string]string{
		"a missing file":     filepath.Join(dir, "absent.json"),
		"an unknown key":     write("unknown.json", `{"clusterz": 1}`),
		"a negative count":   write("negative.json", `{"clusters": -1}`),
		"no namespace":       write("namespaces.json", `{"namespaces_per_cluster": 0}`),
		"no node pool":       write("pools.json", `{"node_pools_per_cluster": 0}`),
		"a file not in JSON": write("text.json", `clusters: 60`),
	} {
		if _, err := loadFleetConfig(path); err == nil {
			t.Errorf("%s: loaded without an error", what)
		}
	}
}

// A page number large enough to overflow page*per_page is a page past the
// end, never a panic.
func TestGitHub_AHugePageIsAnEmptyPage(t *testing.T) {
	_, client, _ := startTestProxy(t, defaultFleetConfig())
	const (
		hugePage     = "9223372036854775807"
		overflowPage = "99999999999999999999"
	)
	cfg := defaultFleetConfig()
	firstPull := strconv.Itoa(cfg.GitHubOpenIssuesPerRepo + cfg.GitHubClosedIssuesPerRepo + 1)
	repo := strings.TrimSuffix(githubIssuesURL, "/issues")
	for _, url := range []string{
		repo + "/issues?state=all&per_page=100&page=" + hugePage,
		repo + "/pulls?state=all&per_page=100&page=" + hugePage,
		repo + "/issues/1/comments?per_page=100&page=" + hugePage,
		repo + "/pulls/" + firstPull + "/files?per_page=100&page=" + hugePage,
		// Too large for an int: still a page past the end, not page 1.
		repo + "/issues?state=all&per_page=100&page=" + overflowPage,
	} {
		resp, err := client.Get(url)
		if err != nil {
			t.Fatalf("%s: %v", url, err)
		}
		var items []map[string]any
		err = json.NewDecoder(resp.Body).Decode(&items)
		_ = resp.Body.Close()
		if err != nil || resp.StatusCode != http.StatusOK || len(items) != 0 {
			t.Errorf("%s: status %d, %d items, %v; want 200 and an empty list", url, resp.StatusCode, len(items), err)
		}
	}
	for _, page := range []string{hugePage, overflowPage} {
		resp, err := client.Get("https://api.github.com/search/issues?q=repo:mock-org/repo-0001+is:issue&per_page=100&page=" + page)
		if err != nil {
			t.Fatal(err)
		}
		var found struct {
			TotalCount int              `json:"total_count"`
			Items      []map[string]any `json:"items"`
		}
		err = json.NewDecoder(resp.Body).Decode(&found)
		_ = resp.Body.Close()
		if err != nil || resp.StatusCode != http.StatusOK || len(found.Items) != 0 || found.TotalCount == 0 {
			t.Errorf("search page %s: status %d, %d items of %d, %v; want 200, no item and the full count", page, resp.StatusCode, len(found.Items), found.TotalCount, err)
		}
	}
}

// The GCP stubs model reads. A write gets 405, and the two reads the APIs
// take as POST still answer.
func TestGCP_RefusesWrites(t *testing.T) {
	cfg := defaultFleetConfig()
	_, client, _ := startTestProxy(t, cfg)
	clusters := "https://container.googleapis.com/v1/projects/" + cfg.ProjectID + "/locations/" + cfg.Location + "/clusters"
	send := func(method, url string) int {
		t.Helper()
		req, err := http.NewRequest(method, url, strings.NewReader(`{}`))
		if err != nil {
			t.Fatal(err)
		}
		resp, err := client.Do(req)
		return status(t, resp, err)
	}
	for what, r := range map[string][2]string{
		"deleting a cluster":   {http.MethodDelete, clusters + "/c-0001"},
		"creating a cluster":   {http.MethodPost, clusters},
		"creating an instance": {http.MethodPost, "https://compute.googleapis.com/compute/v1/projects/" + cfg.ProjectID + "/zones/us-central1-a/instances"},
		"writing log entries":  {http.MethodPost, "https://logging.googleapis.com/v2/entries:write"},
		"testing permissions":  {http.MethodPost, "https://cloudresourcemanager.googleapis.com/v1/projects/" + cfg.ProjectID + ":testIamPermissions"},
	} {
		if got := send(r[0], r[1]); got != http.StatusMethodNotAllowed {
			t.Errorf("%s (%s %s): status %d, want 405", what, r[0], r[1], got)
		}
	}
	for what, r := range map[string][2]string{
		"reading a cluster":    {http.MethodGet, clusters + "/c-0001"},
		"listing log entries":  {http.MethodPost, "https://logging.googleapis.com/v2/entries:list"},
		"querying time series": {http.MethodPost, "https://monitoring.googleapis.com/v3/projects/" + cfg.ProjectID + "/timeSeries:query"},
	} {
		if got := send(r[0], r[1]); got != http.StatusOK {
			t.Errorf("%s (%s %s): status %d, want 200", what, r[0], r[1], got)
		}
	}
}

// The field mask "*" is every field.
func TestContainer_TheStarFieldMaskIsEveryField(t *testing.T) {
	cfg := defaultFleetConfig()
	_, client, _ := startTestProxy(t, cfg)
	resp, err := client.Get("https://container.googleapis.com/v1/projects/" + cfg.ProjectID + "/locations/" + cfg.Location + "/clusters/c-0001?fields=*")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = resp.Body.Close() }()
	var cluster map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&cluster); err != nil {
		t.Fatal(err)
	}
	pools, _ := cluster["nodePools"].([]any)
	if cluster["name"] != "c-0001" || cluster["endpoint"] == nil || len(pools) == 0 {
		t.Errorf("fields=*: %d keys, name %v, %d node pools; want the whole cluster", len(cluster), cluster["name"], len(pools))
	}
}

// On the cluster list, a group that selects every field keeps each cluster
// whole, and a mask the stub cannot read selects nothing: it does not hand
// back fields the caller did not ask for.
func TestContainer_AListMaskSelectsWhatItNames(t *testing.T) {
	cfg := defaultFleetConfig()
	_, client, _ := startTestProxy(t, cfg)
	list := func(mask string) []map[string]any {
		t.Helper()
		resp, err := client.Get("https://container.googleapis.com/v1/projects/" + cfg.ProjectID + "/locations/-/clusters?fields=" + url.QueryEscape(mask))
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = resp.Body.Close() }()
		var out struct {
			Clusters []map[string]any `json:"clusters"`
		}
		if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
			t.Fatal(err)
		}
		if len(out.Clusters) != cfg.Clusters {
			t.Fatalf("mask %q: %d clusters, want %d", mask, len(out.Clusters), cfg.Clusters)
		}
		return out.Clusters
	}
	if whole := list("clusters(*)")[0]; whole["name"] != "c-0001" || whole["masterAuth"] == nil || whole["nodePools"] == nil {
		t.Errorf("clusters(*): %d keys; want the whole cluster", len(whole))
	}
	if named := list("clusters(name,location)")[0]; named["name"] != "c-0001" || len(named) != 2 {
		t.Errorf("clusters(name,location): %v; want the two fields", named)
	}
	for _, mask := range []string{"clusters(name,location", "clusters()", "clusters(nodePools"} {
		if got := list(mask)[0]; got["masterAuth"] != nil || got["endpoint"] != nil || got["nodePools"] != nil {
			t.Errorf("mask %q: %d keys; a mask the stub cannot read selects nothing", mask, len(got))
		}
	}
}

// GraphQL answers the viewer query and refuses a mutation or any other query.
func TestGitHubGraphQL_AnswersTheViewerQueryOnly(t *testing.T) {
	_, client, _ := startTestProxy(t, defaultFleetConfig())
	post := func(query string) int {
		t.Helper()
		body, err := json.Marshal(map[string]string{"query": query})
		if err != nil {
			t.Fatal(err)
		}
		resp, err := client.Post("https://api.github.com/graphql", jsonContentType, strings.NewReader(string(body)))
		return status(t, resp, err)
	}
	for _, query := range []string{`{ viewer { login } }`, `query { viewer { login } }`, `query UserCurrent{viewer{login}}`} {
		if got := post(query); got != http.StatusOK {
			t.Errorf("viewer query %q: status %d, want 200", query, got)
		}
	}
	for what, query := range map[string]string{
		"a mutation":                                      `mutation { createIssue(input: {repositoryId: "r", title: "t"}) { issue { id } } }`,
		"a mutation with a viewer":                        `mutation { addStar(input: {starrableId: "r"}) { starrable { viewerHasStarred } } }`,
		"a repository query":                              `{ repository(owner: "o", name: "r") { pullRequests(first: 10) { nodes { number } } } }`,
		"a body that is not a query":                      ``,
		"a repository query that names a viewer field":    `query { repository(owner: "o", name: "r") { viewerPermission } }`,
		"a viewer query that selects more than the login": `{ viewer { login repositories(first: 5) { nodes { name } } } }`,
	} {
		if got := post(query); got != http.StatusBadRequest {
			t.Errorf("%s: status %d, want 400", what, got)
		}
	}
}

// A cluster has one host name. A name that only parses to the same index is
// not a mocked host.
func TestClusterHost_OnlyTheCanonicalNameIsACluster(t *testing.T) {
	_, client, _ := startTestProxy(t, defaultFleetConfig())
	resp, err := client.Get("https://c-0001.mock-fleet.internal/version")
	if got := status(t, resp, err); got != http.StatusOK {
		t.Fatalf("canonical name: status %d, want 200", got)
	}
	for _, host := range []string{"c-1", "c-+1", "c-00001"} {
		resp, err := client.Get("https://" + host + ".mock-fleet.internal/version")
		if err == nil {
			_ = resp.Body.Close()
			t.Errorf("%s: status %d; want the CONNECT refused", host, resp.StatusCode)
		}
	}
}

// The admin API refuses a config the proxy could not serve, and one with
// data after it.
func TestAdminConfig_RefusesAConfigItCannotServe(t *testing.T) {
	_, client, adminSrv := startTestProxy(t, defaultFleetConfig())
	for what, body := range map[string]string{
		"an empty cluster domain":           `{"cluster_domain": ""}`,
		"a mixed-case cluster domain":       `{"cluster_domain": "Mock.Internal"}`,
		"an empty project":                  `{"project_id": ""}`,
		"data after the config object":      `{"clusters": 2} {"garbage": 1}`,
		"a brace after the config object":   `{"clusters": 2}}`,
		"a bracket after the config object": `{"clusters": 2}]`,
		"a null":                            `null`,
		"a list":                            `[{"clusters": 2}]`,
		// The stub has no relay to a real GitHub: no config makes it one.
		"an upstream to relay GitHub to": `{"github_upstream_passthrough": "https://api.github.com"}`,
	} {
		resp, err := http.Post(adminSrv.URL+adminConfigPath, jsonContentType, strings.NewReader(body))
		if got := status(t, resp, err); got != http.StatusBadRequest {
			t.Errorf("%s: status %d, want 400", what, got)
		}
	}
	resp, err := client.Get("https://c-0001.mock-fleet.internal/version")
	if got := status(t, resp, err); got != http.StatusOK {
		t.Errorf("after the refused configs the cluster answers %d, want 200", got)
	}
}

// throttle_every_n reaches a cluster API server through the farm: some reads
// get 429 with Retry-After and the rest still answer.
func TestThrottleEveryN_ThrottlesClusterReads(t *testing.T) {
	_, client, adminSrv := startTestProxy(t, defaultFleetConfig())
	resp, err := http.Post(adminSrv.URL+adminConfigPath, jsonContentType, strings.NewReader(`{"clusters": 2, "throttle_every_n": 2, "retry_after_seconds": 1}`))
	if got := status(t, resp, err); got != http.StatusOK {
		t.Fatalf("applying the config: status %d", got)
	}
	const reads = 6
	seen := map[int]int{}
	for i := 0; i < reads; i++ {
		resp, err := client.Get(nodesURL)
		if err != nil {
			t.Fatal(err)
		}
		if resp.StatusCode == http.StatusTooManyRequests && resp.Header.Get("Retry-After") == "" {
			t.Error("a 429 without Retry-After")
		}
		_ = resp.Body.Close()
		seen[resp.StatusCode]++
	}
	if seen[http.StatusTooManyRequests] == 0 || seen[http.StatusOK] == 0 || len(seen) != 2 {
		t.Errorf("statuses over %d reads: %v; want both 200 and 429 and no other", reads, seen)
	}
}

// A watch through the tunnel stays open until /admin/expire ends it with a
// 410 status event.
func TestAdminExpire_EndsAWatchThroughTheTunnel(t *testing.T) {
	_, client, adminSrv := startTestProxy(t, defaultFleetConfig())
	ctx, cancel := context.WithTimeout(context.Background(), watchDeadline)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, nodesURL+"?watch=true&resourceVersion=0&allowWatchBookmarks=true", nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("watch: status %d", resp.StatusCode)
	}
	lines := make(chan string)
	go func() {
		defer close(lines)
		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, 1<<20), 1<<24)
		for scanner.Scan() {
			lines <- scanner.Text()
		}
	}()
	// The initial events arrive first; read until the stream is idle is not
	// knowable, so expire once the first event shows the watch is open.
	if _, ok := <-lines; !ok {
		t.Fatal("the watch closed before any event")
	}
	expired, err := http.Post(adminSrv.URL+adminExpirePath, jsonContentType, nil)
	if got := status(t, expired, err); got != http.StatusOK {
		t.Fatalf("expire: status %d", got)
	}
	last := ""
	for line := range lines {
		last = line
	}
	if ctx.Err() != nil {
		t.Fatal("the watch was still open at the deadline")
	}
	if !strings.Contains(last, `"code":410`) {
		t.Errorf("last watch event %.200q; want a 410 status", last)
	}
}

// The Pub/Sub stub models a subscriber. Its three calls take POST only, the
// subscription read takes GET, and any other write is refused.
func TestPubSub_RefusesWhatASubscriberDoesNotDo(t *testing.T) {
	_, client, _ := startTestProxy(t, defaultFleetConfig())
	sub := strings.TrimSuffix(pubsubPullURL, ":pull")
	topic := "https://pubsub.googleapis.com/v1/projects/mock-fleet-project/topics/audit"
	send := func(method, url string) int {
		t.Helper()
		req, err := http.NewRequest(method, url, strings.NewReader(`{}`))
		if err != nil {
			t.Fatal(err)
		}
		resp, err := client.Do(req)
		return status(t, resp, err)
	}
	for what, c := range map[string]struct {
		method, url string
		want        int
	}{
		"a pull":                         {http.MethodPost, sub + ":pull", http.StatusOK},
		"an acknowledge":                 {http.MethodPost, sub + ":acknowledge", http.StatusOK},
		"a deadline change":              {http.MethodPost, sub + ":modifyAckDeadline", http.StatusOK},
		"a subscription read":            {http.MethodGet, sub, http.StatusOK},
		"a publish":                      {http.MethodPost, topic + ":publish", http.StatusMethodNotAllowed},
		"a subscription delete":          {http.MethodDelete, sub, http.StatusMethodNotAllowed},
		"a subscription create":          {http.MethodPut, sub, http.StatusMethodNotAllowed},
		"an acknowledge sent as DELETE":  {http.MethodDelete, sub + ":acknowledge", http.StatusMethodNotAllowed},
		"a pull sent as GET":             {http.MethodGet, sub + ":pull", http.StatusMethodNotAllowed},
		"a pull on a topic":              {http.MethodPost, topic + ":pull", http.StatusMethodNotAllowed},
		"a read the stub does not model": {http.MethodGet, topic, http.StatusNotFound},
	} {
		if got := send(c.method, c.url); got != c.want {
			t.Errorf("%s (%s %s): status %d, want %d", what, c.method, c.url, got, c.want)
		}
	}
}

// A token exchange is a POST; the endpoints answer no other method.
func TestTokenEndpoint_TakesPostOnly(t *testing.T) {
	_, client, _ := startTestProxy(t, defaultFleetConfig())
	for _, url := range []string{"https://oauth2.googleapis.com/token", "https://sts.googleapis.com/v1/token"} {
		resp, err := client.Post(url, "application/x-www-form-urlencoded", strings.NewReader("grant_type=refresh_token"))
		if got := status(t, resp, err); got != http.StatusOK {
			t.Errorf("POST %s: status %d, want 200", url, got)
		}
		revoke := strings.TrimSuffix(url, "token") + "revoke"
		resp, err = client.Post(revoke, "application/x-www-form-urlencoded", strings.NewReader("token=abc"))
		if got := status(t, resp, err); got != http.StatusNotFound {
			t.Errorf("POST %s: status %d, want 404", revoke, got)
		}
		for _, method := range []string{http.MethodGet, http.MethodDelete} {
			req, err := http.NewRequest(method, url, nil)
			if err != nil {
				t.Fatal(err)
			}
			resp, err := client.Do(req)
			if got := status(t, resp, err); got != http.StatusMethodNotAllowed {
				t.Errorf("%s %s: status %d, want 405", method, url, got)
			}
		}
	}
}

// With the auth requirement on, a header counts only when it carries a
// token: a bearer token on any host, or the token scheme on a GitHub host.
func TestRequireAuth_AcceptsOnlyAHeaderWithAToken(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.RequireAuthHeader = true
	_, client, _ := startTestProxy(t, cfg)
	clusters := "https://container.googleapis.com/v1/projects/" + cfg.ProjectID + "/locations/-/clusters"
	for what, c := range map[string]struct {
		url, header string
		want        int
	}{
		"a bearer token":                         {clusters, "Bearer abc", http.StatusOK},
		"a bearer token in lower case":           {clusters, "bearer abc", http.StatusOK},
		"the token scheme on GitHub":             {githubUserURL, "token abc", http.StatusOK},
		"no header":                              {clusters, "", http.StatusUnauthorized},
		"a bearer scheme with no token":          {clusters, "Bearer ", http.StatusUnauthorized},
		"a basic scheme":                         {clusters, "Basic dXNlcjpwYXNz", http.StatusUnauthorized},
		"the token scheme on a Google Cloud API": {clusters, "token abc", http.StatusUnauthorized},
		"the token scheme with no token":         {githubUserURL, "token", http.StatusUnauthorized},
	} {
		req, err := http.NewRequest(http.MethodGet, c.url, nil)
		if err != nil {
			t.Fatal(err)
		}
		if c.header != "" {
			req.Header.Set("Authorization", c.header)
		}
		resp, err := client.Do(req)
		if got := status(t, resp, err); got != c.want {
			t.Errorf("%s (%q on %s): status %d, want %d", what, c.header, c.url, got, c.want)
		}
	}
	// The token endpoints are where a client gets the token, so they are exempt.
	resp, err := client.Post("https://oauth2.googleapis.com/token", jsonContentType, nil)
	if got := status(t, resp, err); got != http.StatusOK {
		t.Errorf("token endpoint without a header: status %d, want 200", got)
	}
}

// /admin/inject-events takes an empty body as one event per cluster and
// refuses a body it cannot decode.
func TestAdminInjectEvents_RefusesABodyItCannotDecode(t *testing.T) {
	_, _, adminSrv := startTestProxy(t, defaultFleetConfig())
	for what, c := range map[string]struct {
		body string
		want int
	}{
		"no body":                   {``, http.StatusOK},
		"a count":                   {`{"per_cluster": 3}`, http.StatusOK},
		"a count of the wrong type": {`{"per_cluster": "3"}`, http.StatusBadRequest},
		"a body not in JSON":        {`per_cluster=3`, http.StatusBadRequest},
		"a misspelled key":          {`{"per_clusters": 3}`, http.StatusBadRequest},
		"data after the object":     {`{"per_cluster": 3} junk`, http.StatusBadRequest},
		"a null":                    {`null`, http.StatusBadRequest},
		"a negative count":          {`{"per_cluster": -3}`, http.StatusBadRequest},
		"a count of zero":           {`{"per_cluster": 0}`, http.StatusBadRequest},
		"an object with no count":   {`{}`, http.StatusBadRequest},
	} {
		resp, err := http.Post(adminSrv.URL+adminInjectPath, jsonContentType, strings.NewReader(c.body))
		if got := status(t, resp, err); got != c.want {
			t.Errorf("%s: status %d, want %d", what, got, c.want)
		}
	}
}

// The count in the query of /admin/inject-events is a positive number or the
// call is refused.
func TestAdminInjectEvents_RefusesACountThatIsNotAPositiveNumber(t *testing.T) {
	_, _, adminSrv := startTestProxy(t, defaultFleetConfig())
	for query, want := range map[string]int{
		"?count=3":   http.StatusOK,
		"?count=abc": http.StatusBadRequest,
		"?count=0":   http.StatusBadRequest,
		"?count=-1":  http.StatusBadRequest,
	} {
		resp, err := http.Post(adminSrv.URL+adminInjectPath+query, jsonContentType, nil)
		if got := status(t, resp, err); got != want {
			t.Errorf("%s: status %d, want %d", query, got, want)
		}
	}
}

// Minting an installation token is a POST; the path answers no other method.
func TestGitHub_AnInstallationTokenTakesPostOnly(t *testing.T) {
	_, client, _ := startTestProxy(t, defaultFleetConfig())
	const tokenURL = "https://api.github.com/app/installations/1/access_tokens"
	for method, want := range map[string]int{
		http.MethodPost:   http.StatusCreated,
		http.MethodGet:    http.StatusMethodNotAllowed,
		http.MethodDelete: http.StatusMethodNotAllowed,
	} {
		req, err := http.NewRequest(method, tokenURL, nil)
		if err != nil {
			t.Fatal(err)
		}
		resp, err := client.Do(req)
		if got := status(t, resp, err); got != want {
			t.Errorf("%s: status %d, want %d", method, got, want)
		}
	}
}

// Over Clusters * DeploymentsPerCluster drift records, every Deployment of
// every cluster is named one time, also when the two counts share a factor.
func TestPubSubDrift_ReachesEveryDeploymentOfEveryCluster(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.Clusters = 4
	cfg.DeploymentsPerCluster = 6
	cfg.PubSubNoiseRatio = 0
	_, client, _ := startTestProxy(t, cfg)
	want := cfg.Clusters * cfg.DeploymentsPerCluster
	seen := map[string]int{}
	records := 0
	for records < want {
		out := pull(t, client)
		if out.ReceivedMessages == nil || len(*out.ReceivedMessages) == 0 {
			t.Fatal("a pull returned no messages")
		}
		for _, m := range *out.ReceivedMessages {
			if records == want {
				break
			}
			raw, err := base64.StdEncoding.DecodeString(m.Message.Data)
			if err != nil {
				t.Fatal(err)
			}
			var entry struct {
				ProtoPayload struct {
					ResourceName string `json:"resourceName"`
				} `json:"protoPayload"`
				Resource struct {
					Labels struct {
						ClusterName string `json:"cluster_name"`
					} `json:"labels"`
				} `json:"resource"`
			}
			if err := json.Unmarshal(raw, &entry); err != nil {
				t.Fatal(err)
			}
			seen[entry.Resource.Labels.ClusterName+" "+entry.ProtoPayload.ResourceName]++
			records++
		}
	}
	if len(seen) != want {
		t.Errorf("%d records named %d Deployments, want %d", records, len(seen), want)
	}
}

// In the last hour of the CA, a leaf that lasts as long as the CA is reused:
// a new one could last no longer.
func TestLeafCert_IsCachedInTheLastHourOfTheCA(t *testing.T) {
	ca, err := newEphemeralCA()
	if err != nil {
		t.Fatal(err)
	}
	ca.cert.NotAfter = time.Now().Add(leafRenewMargin / 2)
	first, err := ca.LeafCert("c-0001.mock-fleet.internal")
	if err != nil {
		t.Fatal(err)
	}
	second, err := ca.LeafCert("c-0001.mock-fleet.internal")
	if err != nil {
		t.Fatal(err)
	}
	if first != second {
		t.Error("the second handshake minted a new leaf")
	}
}

// The search returns at most 1,000 results and still reports the full count.
func TestGitHubSearch_CapsResultsAtOneThousand(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.GitHubClosedPRsPerRepo = 2200 // half are merged: 1,100 matches
	_, client, _ := startTestProxy(t, cfg)
	search := func(page int) (int, []map[string]any) {
		t.Helper()
		resp, err := client.Get("https://api.github.com/search/issues?q=repo:mock-org/repo-0001+is:pr+is:merged&per_page=100&page=" + strconv.Itoa(page))
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = resp.Body.Close() }()
		var found struct {
			TotalCount int              `json:"total_count"`
			Items      []map[string]any `json:"items"`
		}
		if err := json.NewDecoder(resp.Body).Decode(&found); err != nil || resp.StatusCode != http.StatusOK {
			t.Fatalf("page %d: status %d, %v", page, resp.StatusCode, err)
		}
		return found.TotalCount, found.Items
	}
	const lastPage = githubSearchResultCap / 100
	total, items := search(lastPage)
	if total != cfg.GitHubClosedPRsPerRepo/2 || len(items) != 100 {
		t.Errorf("page %d: %d items of %d; want 100 of %d", lastPage, len(items), total, cfg.GitHubClosedPRsPerRepo/2)
	}
	for _, item := range items {
		pr, _ := item["pull_request"].(map[string]any)
		if pr == nil || pr["merged_at"] == nil {
			t.Fatalf("a result that is not a merged pull request: %v", item["number"])
		}
	}
	if _, past := search(lastPage + 1); len(past) != 0 {
		t.Errorf("page %d: %d items past the cap, want none", lastPage+1, len(past))
	}
}

// A label read takes HEAD as it takes GET.
func TestGitHubLabels_AnswerHead(t *testing.T) {
	_, client, _ := startTestProxy(t, defaultFleetConfig())
	repo := strings.TrimSuffix(githubIssuesURL, "/issues")
	for _, url := range []string{repo + "/labels", repo + "/labels/" + githubAuditLabel} {
		resp, err := client.Head(url)
		if got := status(t, resp, err); got != http.StatusOK {
			t.Errorf("HEAD %s: status %d, want 200", url, got)
		}
	}
}

// A config applied through the admin API drops the cluster handlers, so the
// next request is served at the new sizes.
func TestAdminConfig_DropsTheClusterHandlers(t *testing.T) {
	proxy, client, adminSrv := startTestProxy(t, defaultFleetConfig())
	resp, err := client.Get(nodesURL)
	if got := status(t, resp, err); got != http.StatusOK {
		t.Fatalf("warming the cluster: status %d", got)
	}
	if n := proxy.farm.ActiveHandlers(); n != 1 {
		t.Fatalf("%d handlers after one cluster was reached, want 1", n)
	}
	resp, err = http.Post(adminSrv.URL+adminConfigPath, jsonContentType, strings.NewReader(`{"clusters": 3, "nodes_per_cluster": 2}`))
	if got := status(t, resp, err); got != http.StatusOK {
		t.Fatalf("applying the config: status %d", got)
	}
	if n := proxy.farm.ActiveHandlers(); n != 0 {
		t.Errorf("%d handlers after the config was applied, want 0", n)
	}
	listed, err := client.Get(nodesURL)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = listed.Body.Close() }()
	var nodes struct {
		Items []map[string]any `json:"items"`
	}
	if err := json.NewDecoder(listed.Body).Decode(&nodes); err != nil {
		t.Fatal(err)
	}
	if len(nodes.Items) != 2 {
		t.Errorf("%d nodes after the config set 2", len(nodes.Items))
	}
}

// A caller that gives up during the describe delay ends it: the handler
// counts no call for a request that is gone.
func TestDescribeDelay_EndsWhenTheCallerGivesUp(t *testing.T) {
	const (
		delay    = 600 * time.Millisecond
		patience = 100 * time.Millisecond
	)
	cfg := defaultFleetConfig()
	cfg.DescribeDelayMS = int(delay / time.Millisecond)
	proxy, client, _ := startTestProxy(t, cfg)
	ctx, cancel := context.WithTimeout(context.Background(), patience)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "https://container.googleapis.com/v1/projects/"+cfg.ProjectID+"/locations/-/clusters", nil)
	if err != nil {
		t.Fatal(err)
	}
	if resp, err := client.Do(req); err == nil {
		_ = resp.Body.Close()
		t.Fatal("the request answered inside the delay")
	}
	time.Sleep(2 * delay)
	if n := proxy.gcp.containerListCalls.Load(); n != 0 {
		t.Errorf("%d list calls counted for a caller that gave up", n)
	}
}

// An injected event names its cluster by index, so the same Pod of the same
// cluster has the same UID on every call.
func TestInjectEvents_NameTheClusterByIndex(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.Clusters = 3
	cfg.PodsPerCluster = 0
	cfg.EventsPerCluster = 0
	_, client, adminSrv := startTestProxy(t, cfg)
	for _, host := range []string{"c-0001", "c-0002"} {
		resp, err := client.Get("https://" + host + ".mock-fleet.internal/version")
		if got := status(t, resp, err); got != http.StatusOK {
			t.Fatalf("warming %s: status %d", host, got)
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), watchDeadline)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "https://c-0003.mock-fleet.internal/api/v1/events?watch=true&resourceVersion=0", nil)
	if err != nil {
		t.Fatal(err)
	}
	watch, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = watch.Body.Close() }()
	injected, err := http.Post(adminSrv.URL+adminInjectPath, jsonContentType, nil)
	if got := status(t, injected, err); got != http.StatusOK {
		t.Fatalf("inject: status %d", got)
	}
	const wantUID = "mock-pod-uid-3-0"
	scanner := bufio.NewScanner(watch.Body)
	scanner.Buffer(make([]byte, 0, 1<<20), 1<<24)
	for scanner.Scan() {
		line := scanner.Text()
		if !strings.Contains(line, "mock-pod-uid-") {
			continue
		}
		if !strings.Contains(line, `"`+wantUID+`"`) {
			t.Errorf("the event on c-0003 does not carry %s: %.300s", wantUID, line)
		}
		return
	}
	t.Fatal("the watch ended with no injected event")
}

// A per_page too large for an int is the largest page size, as a per_page
// over the limit is: it is not the default.
func TestGitHubPaging_AnOverflowingPerPageIsTheLargestPage(t *testing.T) {
	for query, want := range map[string]int{
		"per_page=99999999999999999999":  githubMaxPerPage,
		"per_page=101":                   githubMaxPerPage,
		"per_page=7":                     7,
		"per_page=-99999999999999999999": githubDefaultPerPage,
		"per_page=x":                     githubDefaultPerPage,
		"":                               githubDefaultPerPage,
	} {
		r := httptest.NewRequest(http.MethodGet, "/repos/o/r/issues?"+query, nil)
		if _, got := parsePageParams(r); got != want {
			t.Errorf("%q: per_page %d, want %d", query, got, want)
		}
	}
}

// A pulled message carries its publish time with the fraction of the second,
// as Pub/Sub does: cut to the second, it is before the pull that made it.
func TestPubSubPull_PublishTimeIsNotBeforeThePull(t *testing.T) {
	_, client, _ := startTestProxy(t, defaultFleetConfig())
	for range 20 {
		before := time.Now()
		resp, err := client.Post("https://pubsub.googleapis.com/v1/projects/mock-fleet-project/subscriptions/audit-sub:pull", jsonContentType, strings.NewReader(`{"maxMessages": 1}`))
		if err != nil {
			t.Fatal(err)
		}
		var out struct {
			ReceivedMessages []struct {
				Message struct {
					PublishTime string `json:"publishTime"`
				} `json:"message"`
			} `json:"receivedMessages"`
		}
		err = json.NewDecoder(resp.Body).Decode(&out)
		_ = resp.Body.Close()
		if err != nil || len(out.ReceivedMessages) != 1 {
			t.Fatalf("pull: %d messages, %v", len(out.ReceivedMessages), err)
		}
		published, err := time.Parse(time.RFC3339Nano, out.ReceivedMessages[0].Message.PublishTime)
		if err != nil {
			t.Fatal(err)
		}
		if published.Before(before) {
			t.Fatalf("publishTime %s is before the pull at %s", published.Format(time.RFC3339Nano), before.UTC().Format(time.RFC3339Nano))
		}
	}
}

// A plain HTTP proxy request gets the host check of a CONNECT, before the
// authorization check: a host the mock does not serve is 502 and counted as
// unmocked egress, also when the request has no token.
func TestPlainHTTPProxy_RefusesAnUnmockedHostBeforeAuth(t *testing.T) {
	cfg := defaultFleetConfig()
	cfg.Clusters = 2
	cfg.RequireAuthHeader = true
	proxy, tunnelClient, _ := startTestProxy(t, cfg)
	plain := &http.Client{Transport: &http.Transport{Proxy: tunnelClient.Transport.(*http.Transport).Proxy}}
	defer plain.CloseIdleConnections()
	unmocked := []string{
		"http://example.com/",
		"http://c-9999." + cfg.ClusterDomain + "/version",
		"http://c-1." + cfg.ClusterDomain + "/version",
		"http://other." + cfg.ClusterDomain + "/",
	}
	for _, target := range unmocked {
		resp, err := plain.Get(target)
		if got := status(t, resp, err); got != http.StatusBadGateway {
			t.Errorf("GET %s: status %d, want 502", target, got)
		}
	}
	if got := proxy.unmockedRefusals.Load(); got != int64(len(unmocked)) {
		t.Errorf("%d unmocked refusals, want %d", got, len(unmocked))
	}
	if got := proxy.missingAuthCount.Load(); got != 0 {
		t.Errorf("%d missing-auth refusals for hosts the mock does not serve, want 0", got)
	}
	// A host the mock serves still reaches the authorization check.
	resp, err := plain.Get("http://c-0001." + cfg.ClusterDomain + "/version")
	if got := status(t, resp, err); got != http.StatusUnauthorized {
		t.Errorf("a cluster host with no token: status %d, want 401", got)
	}
	req, err := http.NewRequest(http.MethodGet, "http://c-0001."+cfg.ClusterDomain+"/version", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set(authHeaderName, "Bearer mock-token")
	resp, err = plain.Do(req)
	if got := status(t, resp, err); got != http.StatusOK {
		t.Errorf("a cluster host with a token: status %d, want 200", got)
	}
}

// A host cluster entry is answered as the cluster object of a get, so a null
// value or an empty name is a broken config and not a cluster.
func TestAHostClusterEntryWithNoObjectOrNoNameIsRefused(t *testing.T) {
	for name, entry := range map[string]map[string]map[string]any{
		"null value": {"install-host": nil},
		"empty name": {"": {"name": ""}},
	} {
		cfg := defaultFleetConfig()
		cfg.HostClusters = entry
		if err := validateFleetConfig(cfg); err == nil {
			t.Errorf("%s: validateFleetConfig accepted %v", name, entry)
		}
	}
	cfg := defaultFleetConfig()
	cfg.HostClusters = map[string]map[string]any{"install-host": {"name": "install-host"}}
	if err := validateFleetConfig(cfg); err != nil {
		t.Errorf("a host cluster with an object was refused: %v", err)
	}
}
