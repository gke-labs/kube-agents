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
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const (
	githubUserURL   = "https://api.github.com/user"
	githubIssuesURL = "https://api.github.com/repos/mock-org/repo-0001/issues"
	pubsubPullURL   = "https://pubsub.googleapis.com/v1/projects/mock-fleet-project/subscriptions/audit-sub:pull"
	jsonContentType = "application/json"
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
