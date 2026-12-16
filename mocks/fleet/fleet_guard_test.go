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
	"os"
	"path/filepath"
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
// any other, on the admin port as on the metadata host.
func TestMetadata_ServesKnownPathsAndRefusesTheRest(t *testing.T) {
	_, _, adminSrv := startTestProxy(t, defaultFleetConfig())
	get := func(path string) (int, string) {
		t.Helper()
		resp, err := http.Get(adminSrv.URL + path)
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

// With the namespace count left to its default, which the fleet config and
// the API server do not share, every Deployment a drift record names is still
// one its cluster serves.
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

	if cfg, err := loadFleetConfig(""); err != nil || cfg != defaults {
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
	const hugePage = "9223372036854775807"
	repo := strings.TrimSuffix(githubIssuesURL, "/issues")
	for _, url := range []string{
		repo + "/issues?state=all&per_page=100&page=" + hugePage,
		repo + "/pulls?state=all&per_page=100&page=" + hugePage,
		repo + "/issues/1/comments?per_page=100&page=" + hugePage,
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
	resp, err := client.Get("https://api.github.com/search/issues?q=repo:mock-org/repo-0001+is:issue&per_page=100&page=" + hugePage)
	if got := status(t, resp, err); got == 0 || got >= http.StatusInternalServerError {
		t.Errorf("search: status %d", got)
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
	if cluster["name"] != "c-0001" || cluster["endpoint"] == nil {
		t.Errorf("fields=*: %d keys, name %v; want the whole cluster", len(cluster), cluster["name"])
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
