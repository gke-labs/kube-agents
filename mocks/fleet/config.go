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
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"

	"github.com/gke-labs/kube-agents/k8s-operator/pkg/fakeapiserver"
)

const (
	defaultProjectID          = "mock-fleet-project"
	defaultLocation           = "us-central1"
	defaultClusterDomain      = "mock-fleet.internal"
	defaultClusters           = 10
	defaultNodesPerCluster    = 100
	defaultNodePools          = 4
	defaultNamespaces         = 10
	defaultPodsPerCluster     = 500
	defaultServices           = 50
	defaultDeployments        = 50
	defaultReplicaSets        = 50
	defaultStatefulSets       = 10
	defaultDaemonSets         = 5
	defaultJobs               = 20
	defaultCronJobs           = 10
	defaultHPAs               = 10
	defaultPDBs               = 10
	defaultResourceQuotas     = 10
	defaultEventsPerCluster   = 200
	defaultGitHubOrg          = "mock-org"
	defaultGitHubRepos        = 10
	defaultGitHubOpenIssues   = 20
	defaultGitHubClosedIssues = 30
	defaultGitHubOpenPRs      = 10
	defaultGitHubClosedPRs    = 40
	defaultGitHubCommentsPR   = 5
	defaultGitHubLedgerComms  = 20
	defaultGitHubPRFiles      = 10
	defaultRetryAfterSeconds  = 5
	defaultPubSubBatchBytes   = 65536
	defaultPubSubNoiseRatio   = 0.25
	trailingJSONMessage       = "invalid body: data after the JSON object"
	notJSONObjectMessage      = "invalid body: must be a JSON object"
	jsonObjectOpen            = '{'
)

// FleetConfig holds the fleet shape, the GitHub history per repository and
// the fault injectors. GitHubRepos is accepted and checked, but the GitHub
// stub does not read it yet: it answers for any owner and repository name.
type FleetConfig struct {
	ProjectID                 string  `json:"project_id"`
	Location                  string  `json:"location"`
	ClusterDomain             string  `json:"cluster_domain"`
	Clusters                  int     `json:"clusters"`
	NodesPerCluster           int     `json:"nodes_per_cluster"`
	NodePoolsPerCluster       int     `json:"node_pools_per_cluster"`
	NamespacesPerCluster      int     `json:"namespaces_per_cluster"`
	PodsPerCluster            int     `json:"pods_per_cluster"`
	ServicesPerCluster        int     `json:"services_per_cluster"`
	DeploymentsPerCluster     int     `json:"deployments_per_cluster"`
	ReplicaSetsPerCluster     int     `json:"replica_sets_per_cluster"`
	StatefulSetsPerCluster    int     `json:"stateful_sets_per_cluster"`
	DaemonSetsPerCluster      int     `json:"daemon_sets_per_cluster"`
	JobsPerCluster            int     `json:"jobs_per_cluster"`
	CronJobsPerCluster        int     `json:"cron_jobs_per_cluster"`
	HPAsPerCluster            int     `json:"hpas_per_cluster"`
	PDBsPerCluster            int     `json:"pdbs_per_cluster"`
	ResourceQuotasPerCluster  int     `json:"resource_quotas_per_cluster"`
	EventsPerCluster          int     `json:"events_per_cluster"`
	WatchListUnsupported      bool    `json:"watch_list_unsupported"`
	GitHubOrg                 string  `json:"github_org"`
	GitHubRepos               int     `json:"github_repos"`
	GitHubOpenIssuesPerRepo   int     `json:"github_open_issues_per_repo"`
	GitHubClosedIssuesPerRepo int     `json:"github_closed_issues_per_repo"`
	GitHubOpenPRsPerRepo      int     `json:"github_open_prs_per_repo"`
	GitHubClosedPRsPerRepo    int     `json:"github_closed_prs_per_repo"`
	GitHubCommentsPerPR       int     `json:"github_comments_per_pr"`
	GitHubCommentsPerLedger   int     `json:"github_comments_per_ledger_issue"`
	GitHubFilesPerPR          int     `json:"github_files_per_pr"`
	ThrottleEveryN            int64   `json:"throttle_every_n"`
	RetryAfterSeconds         int     `json:"retry_after_seconds"`
	PubSubBatchBytes          int     `json:"pubsub_batch_bytes"`
	PubSubNoiseRatio          float64 `json:"pubsub_node_lease_ratio"`
	DescribeDelayMS           int     `json:"describe_delay_ms"`
	NodePoolExtraAnnotations  int     `json:"node_pool_extra_annotations"`
	RequireAuthHeader         bool    `json:"require_auth_header"`
	// HostClusters maps a cluster name to the Container API describe of a
	// real cluster, which the mock answers verbatim on a get and leaves out
	// of the list. The install under test reads its own host cluster by name
	// when the credential broker starts; with every Container API call sent
	// to the mock, that read needs an answer that leads to the real cluster.
	HostClusters map[string]map[string]any `json:"host_clusters,omitempty"`
}

func defaultFleetConfig() FleetConfig {
	return FleetConfig{
		ProjectID:                 defaultProjectID,
		Location:                  defaultLocation,
		ClusterDomain:             defaultClusterDomain,
		Clusters:                  defaultClusters,
		NodesPerCluster:           defaultNodesPerCluster,
		NodePoolsPerCluster:       defaultNodePools,
		NamespacesPerCluster:      defaultNamespaces,
		PodsPerCluster:            defaultPodsPerCluster,
		ServicesPerCluster:        defaultServices,
		DeploymentsPerCluster:     defaultDeployments,
		ReplicaSetsPerCluster:     defaultReplicaSets,
		StatefulSetsPerCluster:    defaultStatefulSets,
		DaemonSetsPerCluster:      defaultDaemonSets,
		JobsPerCluster:            defaultJobs,
		CronJobsPerCluster:        defaultCronJobs,
		HPAsPerCluster:            defaultHPAs,
		PDBsPerCluster:            defaultPDBs,
		ResourceQuotasPerCluster:  defaultResourceQuotas,
		EventsPerCluster:          defaultEventsPerCluster,
		GitHubOrg:                 defaultGitHubOrg,
		GitHubRepos:               defaultGitHubRepos,
		GitHubOpenIssuesPerRepo:   defaultGitHubOpenIssues,
		GitHubClosedIssuesPerRepo: defaultGitHubClosedIssues,
		GitHubOpenPRsPerRepo:      defaultGitHubOpenPRs,
		GitHubClosedPRsPerRepo:    defaultGitHubClosedPRs,
		GitHubCommentsPerPR:       defaultGitHubCommentsPR,
		GitHubCommentsPerLedger:   defaultGitHubLedgerComms,
		GitHubFilesPerPR:          defaultGitHubPRFiles,
		RetryAfterSeconds:         defaultRetryAfterSeconds,
		PubSubBatchBytes:          defaultPubSubBatchBytes,
		PubSubNoiseRatio:          defaultPubSubNoiseRatio,
	}
}

func validateFleetConfig(cfg FleetConfig) error {
	nonNegative := []struct {
		name string
		val  int
	}{
		{"clusters", cfg.Clusters},
		{"nodes_per_cluster", cfg.NodesPerCluster},
		{"pods_per_cluster", cfg.PodsPerCluster},
		{"services_per_cluster", cfg.ServicesPerCluster},
		{"deployments_per_cluster", cfg.DeploymentsPerCluster},
		{"replica_sets_per_cluster", cfg.ReplicaSetsPerCluster},
		{"stateful_sets_per_cluster", cfg.StatefulSetsPerCluster},
		{"daemon_sets_per_cluster", cfg.DaemonSetsPerCluster},
		{"jobs_per_cluster", cfg.JobsPerCluster},
		{"cron_jobs_per_cluster", cfg.CronJobsPerCluster},
		{"hpas_per_cluster", cfg.HPAsPerCluster},
		{"pdbs_per_cluster", cfg.PDBsPerCluster},
		{"resource_quotas_per_cluster", cfg.ResourceQuotasPerCluster},
		{"events_per_cluster", cfg.EventsPerCluster},
		{"github_repos", cfg.GitHubRepos},
		{"github_open_issues_per_repo", cfg.GitHubOpenIssuesPerRepo},
		{"github_closed_issues_per_repo", cfg.GitHubClosedIssuesPerRepo},
		{"github_open_prs_per_repo", cfg.GitHubOpenPRsPerRepo},
		{"github_closed_prs_per_repo", cfg.GitHubClosedPRsPerRepo},
		{"github_comments_per_pr", cfg.GitHubCommentsPerPR},
		{"github_comments_per_ledger_issue", cfg.GitHubCommentsPerLedger},
		{"github_files_per_pr", cfg.GitHubFilesPerPR},
		{"retry_after_seconds", cfg.RetryAfterSeconds},
		{"pubsub_batch_bytes", cfg.PubSubBatchBytes},
		{"describe_delay_ms", cfg.DescribeDelayMS},
		{"node_pool_extra_annotations", cfg.NodePoolExtraAnnotations},
	}
	for _, field := range nonNegative {
		if field.val < 0 {
			return fmt.Errorf("invalid %s=%d: must be >= 0", field.name, field.val)
		}
	}
	// The API server reads a zero for these two as "not set" and serves its
	// own default, so a zero here would not be the count the config reports.
	positive := []struct {
		name string
		val  int
	}{
		{"node_pools_per_cluster", cfg.NodePoolsPerCluster},
		{"namespaces_per_cluster", cfg.NamespacesPerCluster},
	}
	for _, field := range positive {
		if field.val < 1 {
			return fmt.Errorf("invalid %s=%d: must be >= 1", field.name, field.val)
		}
	}
	if cfg.ThrottleEveryN < 0 {
		return fmt.Errorf("invalid throttle_every_n=%d: must be >= 0", cfg.ThrottleEveryN)
	}
	if math.IsNaN(cfg.PubSubNoiseRatio) || cfg.PubSubNoiseRatio < 0 || cfg.PubSubNoiseRatio > 1 {
		return fmt.Errorf("invalid pubsub_node_lease_ratio=%v: must be in [0, 1]", cfg.PubSubNoiseRatio)
	}
	if cfg.ProjectID == "" {
		return errors.New("invalid project_id: must not be empty")
	}
	// The proxy lowercases a host before it compares it with the domain.
	if cfg.ClusterDomain == "" || cfg.ClusterDomain != strings.ToLower(cfg.ClusterDomain) {
		return fmt.Errorf("invalid cluster_domain %q: must be a non-empty lowercase name", cfg.ClusterDomain)
	}
	// A get of a host cluster answers its value as the cluster object.
	for name, describe := range cfg.HostClusters {
		if name == "" || describe == nil {
			return fmt.Errorf("invalid host_clusters entry %q: the name must not be empty and the value must be an object", name)
		}
	}
	return nil
}

// decodeJSONObject reads one JSON object from r over into. It refuses a value
// that is not an object (a null would leave into as it was), a key into does
// not have and anything after the object.
func decodeJSONObject(r io.Reader, into any) error {
	dec := json.NewDecoder(r)
	var raw json.RawMessage
	if err := dec.Decode(&raw); err != nil {
		return err
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return errors.New(trailingJSONMessage)
	}
	if trimmed := bytes.TrimSpace(raw); len(trimmed) == 0 || trimmed[0] != jsonObjectOpen {
		return errors.New(notJSONObjectMessage)
	}
	obj := json.NewDecoder(bytes.NewReader(raw))
	obj.DisallowUnknownFields()
	return obj.Decode(into)
}

func loadFleetConfig(path string) (FleetConfig, error) {
	cfg := defaultFleetConfig()
	if path == "" {
		return cfg, nil
	}
	cleaned := filepath.Clean(path)
	// #nosec G304 -- operator-supplied --profile path
	raw, err := os.ReadFile(cleaned)
	if err != nil {
		return cfg, err
	}
	if err := decodeJSONObject(bytes.NewReader(raw), &cfg); err != nil {
		return cfg, err
	}
	if err := validateFleetConfig(cfg); err != nil {
		return cfg, err
	}
	return cfg, nil
}

func (c FleetConfig) clusterSizes() fakeapiserver.Sizes {
	return fakeapiserver.Sizes{
		Nodes:          c.NodesPerCluster,
		NodePools:      c.NodePoolsPerCluster,
		Namespaces:     c.NamespacesPerCluster,
		Pods:           c.PodsPerCluster,
		Services:       c.ServicesPerCluster,
		Deployments:    c.DeploymentsPerCluster,
		ReplicaSets:    c.ReplicaSetsPerCluster,
		StatefulSets:   c.StatefulSetsPerCluster,
		DaemonSets:     c.DaemonSetsPerCluster,
		Jobs:           c.JobsPerCluster,
		CronJobs:       c.CronJobsPerCluster,
		HPAs:           c.HPAsPerCluster,
		PDBs:           c.PDBsPerCluster,
		ResourceQuotas: c.ResourceQuotasPerCluster,
		Events:         c.EventsPerCluster,
	}
}

// ConfigStore guards live FleetConfig updates from the admin API.
type ConfigStore struct {
	mu  sync.RWMutex
	cfg FleetConfig
	// requireAuth is the --require-auth flag. It is process policy, not part
	// of a profile, so a config applied through the admin API cannot turn it
	// off.
	requireAuth bool
}

func newConfigStore(initial FleetConfig) *ConfigStore {
	return &ConfigStore{cfg: initial}
}

func (s *ConfigStore) Get() FleetConfig {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.cfg
}

// Set replaces the live config and returns what it stored, which carries the
// pinned auth requirement whatever next asked for.
func (s *ConfigStore) Set(next FleetConfig) FleetConfig {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.requireAuth {
		next.RequireAuthHeader = true
	}
	s.cfg = next
	return next
}

// PinRequireAuth makes the auth requirement hold for every later Set.
func (s *ConfigStore) PinRequireAuth() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.requireAuth = true
	s.cfg.RequireAuthHeader = true
}
