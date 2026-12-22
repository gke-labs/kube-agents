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
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/gke-labs/kube-agents/k8s-operator/pkg/fakeapiserver"
)

const (
	containerHost            = "container.googleapis.com"
	pubsubHost               = "pubsub.googleapis.com"
	computeHost              = "compute.googleapis.com"
	crmHost                  = "cloudresourcemanager.googleapis.com"
	monitoringHost           = "monitoring.googleapis.com"
	loggingHost              = "logging.googleapis.com"
	oauth2Host               = "oauth2.googleapis.com"
	stsHost                  = "sts.googleapis.com"
	oauth2TokenPath          = "/token"
	stsTokenPath             = "/v1/token"
	containerPathMinParts    = 6
	containerPathGetParts    = 7
	containerPathPoolsParts  = 8
	containerPathVersion     = "v1"
	containerPathProjects    = "projects"
	containerPathLocations   = "locations"
	containerPathZones       = "zones"
	containerPathClusters    = "clusters"
	containerPathNodePools   = "nodePools"
	containerAllLocations    = "-"
	fieldMaskAll             = "*"
	gkeClusterIDFormat       = "mock-cluster-id-%04d"
	gkeEndpointFormat        = "10.200.%d.%d"
	pubsubAckIDFormat        = "ack-%d"
	pubsubMessageIDFormat    = "msg-%d"
	loggingEntriesListSuffix = "/entries:list"
	monitoringQuerySuffix    = "/timeSeries:query"
	gkeControlPlaneVer       = "1.34.1-gke.1000000"
	gkeClusterCreateTime     = "2026-01-15T00:00:00Z"
	gkeClusterEndpointOctets = 256
	gkePoolNameFormat        = "pool-%d"
	gkeTeamModulo            = 25
	gkeTierModulo            = 4
	gkePodCIDRSize           = 24
	gkePoolZonesCount        = 3
	gkeMachineType           = "n2-standard-8"
	gkeDiskSizeGB            = 100
	gkeDiskType              = "pd-balanced"
	gkeImageType             = "COS_CONTAINERD"
	gkeNetworkName           = "default"
	gkeSubnetworkName        = "default"
	gkeClusterCIDR           = "10.4.0.0/14"
	gkeServicesCIDR          = "10.8.0.0/20"
	gkeMaxPodsPerNode        = 110
	gkePoolMaxNodes          = 100
	gkePoolSurge             = 1
	gkeExtraMetaCount        = 20
	gkeExtraLabelCount       = 16
	gkeExtraTaintCount       = 4
	gkeExtraScopeCount       = 8
	pubsubAckSuffix          = ":acknowledge"
	pubsubModifyAckSuffix    = ":modifyAckDeadline"
	pubsubPullSuffix         = ":pull"
	pubsubSubscriptionsPath  = "/subscriptions/"
	pubsubAckDeadlineSeconds = 60
	pubsubLeasePrincipal     = "system:serviceaccount:kube-system:node-controller"
	pubsubUserPrincipal      = "platform-eng@example.com"
	// pubsubDeploymentResourceFormat takes the namespace and the name.
	pubsubDeploymentResourceFormat = "apps/v1/namespaces/%s/deployments/%s"
	pubsubAuditServiceName         = "k8s.io"
	pubsubInsertIDFormat           = "mock-audit-%d"
	pubsubMaxPullMsgs              = 100
	pubsubBaseOverheadBytes        = 64
	pubsubPctBase                  = 100
	pubsubLeaseModulo              = 1000
	pubsubDefaultPadBytes          = 256
	pubsubLargeBatchCutoff         = 1 << 20
	pubsubLargePadDivisor          = 16
	pubsubMaxPadBytes              = 512 << 10
	pubsubMsgEnvelopeBytes         = 128
	computeCPULimit                = 100000
	computeVCPUsPerNode            = 8
	computeIPAddressLimit          = 10000
	crmDefaultProjectNumber        = "100000000001"
	contentTypeJSON                = "application/json"
	// #nosec G101 -- synthetic mock token, never a real credential
	syntheticBearerValue = "mock-fleet-synthetic-bearer"
)

var defaultOAuthScopes = []string{
	"https://www.googleapis.com/auth/devstorage.read_only",
	"https://www.googleapis.com/auth/logging.write",
	"https://www.googleapis.com/auth/monitoring",
	"https://www.googleapis.com/auth/servicecontrol",
	"https://www.googleapis.com/auth/service.management.readonly",
	"https://www.googleapis.com/auth/trace.append",
	"https://www.googleapis.com/auth/cloud-platform",
	"https://www.googleapis.com/auth/compute.readonly",
}

// GCPHandler serves procedural Container, Pub/Sub, Compute, CRM, Monitoring,
// and Logging API responses backed by the active FleetConfig.
type GCPHandler struct {
	store *ConfigStore
	ca    *EphemeralCA
	farm  *ClusterFarm

	containerListCalls atomic.Int64
	containerGetCalls  atomic.Int64
	pubsubPullCalls    atomic.Int64
	pubsubAckCalls     atomic.Int64
	maxResponseBytes   atomic.Int64
	pubsubSeq          atomic.Int64
	pubsubDriftSeq     atomic.Int64
}

func newGCPHandler(store *ConfigStore, ca *EphemeralCA, farm *ClusterFarm) *GCPHandler {
	return &GCPHandler{store: store, ca: ca, farm: farm}
}

func (g *GCPHandler) recordBytes(n int) {
	v := int64(n)
	for {
		cur := g.maxResponseBytes.Load()
		if v <= cur || g.maxResponseBytes.CompareAndSwap(cur, v) {
			return
		}
	}
}

func (g *GCPHandler) writeJSON(w http.ResponseWriter, code int, body any) {
	raw, err := json.Marshal(body)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	g.recordBytes(len(raw))
	w.Header().Set("Content-Type", contentTypeJSON)
	w.WriteHeader(code)
	_, _ = w.Write(raw)
}

// refuseWrite answers 405 for a request that is not a read, and reports
// whether it did. The Container, Compute, Resource Manager, observability and
// Pub/Sub stubs call it for a write they do not model; a 200 and a read body for a write would be a
// cluster the caller believes it deleted or a log entry it believes it wrote.
func refuseWrite(w http.ResponseWriter, r *http.Request) bool {
	if r.Method == http.MethodGet || r.Method == http.MethodHead {
		return false
	}
	http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
	return true
}

func (g *GCPHandler) ServeContainer(w http.ResponseWriter, r *http.Request) {
	if refuseWrite(w, r) {
		return
	}
	cfg := g.store.Get()
	if cfg.DescribeDelayMS > 0 {
		// A caller that gave up ends the delay: the handler does not build
		// a response, or count a call, for a request that is gone.
		delay := time.NewTimer(time.Duration(cfg.DescribeDelayMS) * time.Millisecond)
		select {
		case <-delay.C:
		case <-r.Context().Done():
			delay.Stop()
			return
		}
	}
	// Paths:
	//   /v1/projects/{project}/locations/{location}/clusters
	//   /v1/projects/{project}/locations/{location}/clusters/{cluster}
	//   /v1/projects/{project}/locations/{location}/clusters/{cluster}/nodePools
	//   /v1/projects/{project}/zones/{zone}/clusters[/{cluster}]
	parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
	if len(parts) < containerPathMinParts ||
		parts[0] != containerPathVersion ||
		parts[1] != containerPathProjects ||
		(parts[3] != containerPathLocations && parts[3] != containerPathZones) ||
		parts[5] != containerPathClusters {
		http.NotFound(w, r)
		return
	}
	project := parts[2]
	location := parts[4]
	fields := r.URL.Query().Get("fields")

	switch len(parts) {
	case containerPathMinParts:
		g.containerListCalls.Add(1)
		clusters := make([]map[string]any, 0, cfg.Clusters)
		for i := 1; i <= cfg.Clusters; i++ {
			loc := cfg.Location
			if location != containerAllLocations && location != loc {
				continue
			}
			clusters = append(clusters, g.buildClusterObj(cfg, project, loc, i, fields))
		}
		g.writeJSON(w, http.StatusOK, map[string]any{"clusters": clusters})
	case containerPathGetParts:
		g.containerGetCalls.Add(1)
		// A host cluster is a real one, in its own region or zone, so it
		// is answered at any location.
		if host, isHost := cfg.HostClusters[parts[6]]; isHost {
			g.writeJSON(w, http.StatusOK, applyFieldProjection(host, fields))
			return
		}
		if location != cfg.Location {
			http.NotFound(w, r)
			return
		}
		idx, ok := parseClusterIndex(parts[6], cfg.ClusterDomain)
		if !ok || idx > cfg.Clusters || parts[6] != clusterName(idx) {
			http.NotFound(w, r)
			return
		}
		g.writeJSON(w, http.StatusOK, g.buildClusterObj(cfg, project, location, idx, fields))
	case containerPathPoolsParts:
		if parts[7] != containerPathNodePools || location != cfg.Location {
			http.NotFound(w, r)
			return
		}
		idx, ok := parseClusterIndex(parts[6], cfg.ClusterDomain)
		if !ok || idx > cfg.Clusters || parts[6] != clusterName(idx) {
			http.NotFound(w, r)
			return
		}
		pools := g.buildNodePools(cfg, project, location, clusterName(idx))
		g.writeJSON(w, http.StatusOK, map[string]any{"nodePools": pools})
	default:
		http.NotFound(w, r)
	}
}

// buildClusterObj creates a realistic GKE Container API Cluster payload.
// When fields is non-empty and omits nodePools (e.g. a Google API partial
// response mask such as endpoint,masterAuth/clusterCaCertificate,controlPlaneEndpointsConfig),
// nodePools are omitted so callers that project fields avoid multi-MiB payloads.
func (g *GCPHandler) buildClusterObj(cfg FleetConfig, project, location string, index int, fields string) map[string]any {
	name := clusterName(index)
	dnsEndpoint := g.farm.clusterHost(index)
	allowExternal := true
	ipEnabled := false
	base := map[string]any{
		"id":                    fmt.Sprintf(gkeClusterIDFormat, index),
		"name":                  name,
		"location":              location,
		"zone":                  location,
		"status":                "RUNNING",
		"currentMasterVersion":  gkeControlPlaneVer,
		"currentNodeVersion":    gkeControlPlaneVer,
		"currentNodeCount":      cfg.NodesPerCluster,
		"initialClusterVersion": gkeControlPlaneVer,
		"createTime":            gkeClusterCreateTime,
		"network":               gkeNetworkName,
		"subnetwork":            gkeSubnetworkName,
		"clusterIpv4Cidr":       gkeClusterCIDR,
		"servicesIpv4Cidr":      gkeServicesCIDR,
		"endpoint":              fmt.Sprintf(gkeEndpointFormat, (index/gkeClusterEndpointOctets)%gkeClusterEndpointOctets, index%gkeClusterEndpointOctets),
		"selfLink":              fmt.Sprintf("https://container.googleapis.com/v1/projects/%s/locations/%s/clusters/%s", project, location, name),
		"masterAuth": map[string]any{
			"clusterCaCertificate": g.ca.CertBase64(),
		},
		"controlPlaneEndpointsConfig": map[string]any{
			"dnsEndpointConfig": map[string]any{
				"endpoint":             dnsEndpoint,
				"allowExternalTraffic": allowExternal,
			},
			"ipEndpointsConfig": map[string]any{
				"enabled": ipEnabled,
			},
		},
		"releaseChannel": map[string]any{"channel": "REGULAR"},
		"autopilot":      map[string]any{"enabled": false},
		"workloadIdentityConfig": map[string]any{
			"workloadPool": project + ".svc.id.goog",
		},
		"shieldedNodes":    map[string]any{"enabled": true},
		"datapathProvider": "ADVANCED_DATAPATH",
		"loggingConfig": map[string]any{
			"componentConfig": map[string]any{"enableComponents": []string{"SYSTEM_COMPONENTS", "WORKLOADS"}},
		},
		"monitoringConfig": map[string]any{
			"componentConfig":         map[string]any{"enableComponents": []string{"SYSTEM_COMPONENTS"}},
			"managedPrometheusConfig": map[string]any{"enabled": true},
		},
	}
	if fields == "" || strings.Contains(fields, fieldMaskAll) || strings.Contains(fields, containerPathNodePools) {
		base[containerPathNodePools] = g.buildNodePools(cfg, project, location, name)
	}
	if fields != "" {
		return applyFieldProjection(base, fields)
	}
	return base
}

// splitTopLevelCommas splits s on commas that occur at parenthesis depth 0.
func splitTopLevelCommas(s string) []string {
	var parts []string
	depth := 0
	start := 0
	for i := 0; i < len(s); i++ {
		switch s[i] {
		case '(':
			depth++
		case ')':
			if depth > 0 {
				depth--
			}
		case ',':
			if depth == 0 {
				parts = append(parts, s[start:i])
				start = i + 1
			}
		}
	}
	parts = append(parts, s[start:])
	return parts
}

func topFieldName(tok string) string {
	tok = strings.TrimSpace(tok)
	if cut := strings.IndexAny(tok, "/("); cut >= 0 {
		tok = tok[:cut]
	}
	return strings.TrimSpace(tok)
}

// applyFieldProjection performs depth-aware top-level Google API ?fields=
// filtering for cluster objects, handling direct cluster masks
// ("endpoint,masterAuth/clusterCaCertificate"), nested sub-selections
// ("clusters(name,nodePools(name,location,status))"), combined selectors
// ("clusters/name,clusters(location)"), and list masks
// ("clusters(name,location),missingZones").
func applyFieldProjection(obj map[string]any, fields string) map[string]any {
	mask := strings.TrimSpace(fields)
	if mask == "" || mask == fieldMaskAll {
		return obj
	}
	topTokens := splitTopLevelCommas(mask)
	clustersPrefix := containerPathClusters + "/"
	clustersGroupPrefix := containerPathClusters + "("

	hasClustersSelector := false
	for _, raw := range topTokens {
		tok := strings.TrimSpace(raw)
		if strings.HasPrefix(tok, clustersGroupPrefix) || strings.HasPrefix(tok, clustersPrefix) {
			hasClustersSelector = true
			break
		}
	}

	allowed := map[string]bool{}
	for _, raw := range topTokens {
		tok := strings.TrimSpace(raw)
		if tok == "" {
			continue
		}
		if strings.HasPrefix(tok, clustersGroupPrefix) && strings.HasSuffix(tok, ")") {
			inner := tok[len(clustersGroupPrefix) : len(tok)-1]
			for _, sub := range splitTopLevelCommas(inner) {
				if name := topFieldName(sub); name != "" {
					allowed[name] = true
				}
			}
			continue
		}
		if rest, ok := strings.CutPrefix(tok, clustersPrefix); ok {
			if name := topFieldName(rest); name != "" {
				allowed[name] = true
			}
			continue
		}
		if hasClustersSelector {
			continue
		}
		if name := topFieldName(tok); name != "" {
			allowed[name] = true
		}
	}
	// A group that selects every field keeps the object whole. A mask
	// that names no field (an unclosed group, an empty one) selects
	// nothing: the whole object for a mask the stub cannot read would be
	// fields the caller did not ask for.
	if allowed[fieldMaskAll] {
		return obj
	}
	out := make(map[string]any, len(allowed))
	for k, v := range obj {
		if allowed[k] {
			out[k] = v
		}
	}
	return out
}

func (g *GCPHandler) buildNodePools(cfg FleetConfig, project, location, cluster string) []map[string]any {
	count := cfg.NodePoolsPerCluster
	if count <= 0 {
		count = defaultNodePools
	}
	perPoolNodes := cfg.NodesPerCluster / count
	if perPoolNodes < 1 {
		perPoolNodes = 1
	}
	pools := make([]map[string]any, 0, count)
	for p := 0; p < count; p++ {
		poolName := fmt.Sprintf(gkePoolNameFormat, p)
		labels := map[string]string{
			"cloud.google.com/gke-nodepool": poolName,
			"team":                          fmt.Sprintf("team-%d", p%gkeTeamModulo),
			"environment":                   "production",
			"workload-class":                fmt.Sprintf("tier-%d", p%gkeTierModulo),
		}
		for l := 0; l < gkeExtraLabelCount+cfg.NodePoolExtraAnnotations; l++ {
			labels[fmt.Sprintf("platform.example.io/attribute-%02d", l)] = fmt.Sprintf("value-%s-%02d-production-workload-selector", poolName, l)
		}
		metadata := map[string]string{
			"disable-legacy-endpoints": "true",
		}
		for m := 0; m < gkeExtraMetaCount+cfg.NodePoolExtraAnnotations; m++ {
			metadata[fmt.Sprintf("gke-node-metadata-%02d", m)] = fmt.Sprintf("cluster=%s,pool=%s,region=%s,key=%02d,config=enabled", cluster, poolName, location, m)
		}
		taints := make([]map[string]string, 0, gkeExtraTaintCount)
		for t := 0; t < gkeExtraTaintCount; t++ {
			taints = append(taints, map[string]string{
				"key":    fmt.Sprintf("workload.example.io/dedicated-%d", t),
				"value":  poolName,
				"effect": "NO_SCHEDULE",
			})
		}
		igURLs := []string{
			fmt.Sprintf("https://www.googleapis.com/compute/v1/projects/%s/zones/%s-a/instanceGroupManagers/gke-%s-%s-grp-a", project, location, cluster, poolName),
			fmt.Sprintf("https://www.googleapis.com/compute/v1/projects/%s/zones/%s-b/instanceGroupManagers/gke-%s-%s-grp-b", project, location, cluster, poolName),
			fmt.Sprintf("https://www.googleapis.com/compute/v1/projects/%s/zones/%s-c/instanceGroupManagers/gke-%s-%s-grp-c", project, location, cluster, poolName),
		}
		pools = append(pools, map[string]any{
			"name":              poolName,
			"version":           gkeControlPlaneVer,
			"status":            "RUNNING",
			"initialNodeCount":  perPoolNodes,
			"selfLink":          fmt.Sprintf("https://container.googleapis.com/v1/projects/%s/locations/%s/clusters/%s/nodePools/%s", project, location, cluster, poolName),
			"locations":         []string{location + "-a", location + "-b", location + "-c"},
			"instanceGroupUrls": igURLs,
			"podIpv4CidrSize":   gkePodCIDRSize,
			"config": map[string]any{
				"machineType":            gkeMachineType,
				"diskSizeGb":             gkeDiskSizeGB,
				"diskType":               gkeDiskType,
				"imageType":              gkeImageType,
				"oauthScopes":            defaultOAuthScopes[:gkeExtraScopeCount],
				"serviceAccount":         "default",
				"labels":                 labels,
				"metadata":               metadata,
				"taints":                 taints,
				"shieldedInstanceConfig": map[string]any{"enableSecureBoot": true, "enableIntegrityMonitoring": true},
				"workloadMetadataConfig": map[string]any{"mode": "GKE_METADATA"},
				"loggingConfig":          map[string]any{"variantConfig": map[string]any{"variant": "DEFAULT"}},
				"bootDiskKmsKey":         "",
				"tags":                   []string{"gke-node", cluster, poolName},
			},
			"autoscaling": map[string]any{
				"enabled":           true,
				"minNodeCount":      1,
				"maxNodeCount":      gkePoolMaxNodes,
				"locationPolicy":    "BALANCED",
				"totalMinNodeCount": gkePoolZonesCount,
				"totalMaxNodeCount": gkePoolMaxNodes * gkePoolZonesCount,
			},
			"management": map[string]any{
				"autoUpgrade": true,
				"autoRepair":  true,
			},
			"maxPodsConstraint": map[string]any{
				"maxPodsPerNode": strconv.Itoa(gkeMaxPodsPerNode),
			},
			"upgradeSettings": map[string]any{
				"strategy":       "SURGE",
				"maxSurge":       gkePoolSurge,
				"maxUnavailable": 0,
			},
			"networkConfig": map[string]any{
				"createPodRange":     false,
				"podRange":           "pods",
				"podIpv4CidrBlock":   gkeClusterCIDR,
				"enablePrivateNodes": true,
			},
			"conditions": []map[string]any{
				{"code": "UNKNOWN", "message": "NodePool is running normally", "canonicalCode": "OK"},
			},
		})
	}
	return pools
}

func (g *GCPHandler) ServePubSub(w http.ResponseWriter, r *http.Request) {
	cfg := g.store.Get()
	// The stub models a subscriber: pull, acknowledge and modifyAckDeadline,
	// which the API takes as POST, and the read of a subscription. Any other
	// method on those, and any other write (publish, create, delete), is
	// refused, as the other Google Cloud stubs refuse a write.
	isAction := strings.Contains(r.URL.Path, pubsubSubscriptionsPath) &&
		(strings.HasSuffix(r.URL.Path, pubsubAckSuffix) ||
			strings.HasSuffix(r.URL.Path, pubsubModifyAckSuffix) ||
			strings.HasSuffix(r.URL.Path, pubsubPullSuffix))
	if isAction && r.Method != http.MethodPost {
		http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
		return
	}
	if !isAction && refuseWrite(w, r) {
		return
	}
	if strings.HasSuffix(r.URL.Path, pubsubAckSuffix) {
		g.pubsubAckCalls.Add(1)
		g.writeJSON(w, http.StatusOK, map[string]any{})
		return
	}
	if strings.HasSuffix(r.URL.Path, pubsubModifyAckSuffix) {
		g.writeJSON(w, http.StatusOK, map[string]any{})
		return
	}
	if r.Method == http.MethodGet && strings.Contains(r.URL.Path, pubsubSubscriptionsPath) {
		subName := strings.TrimPrefix(r.URL.Path, "/v1/")
		g.writeJSON(w, http.StatusOK, map[string]any{
			"name":               subName,
			"ackDeadlineSeconds": pubsubAckDeadlineSeconds,
		})
		return
	}
	if !isAction || !strings.HasSuffix(r.URL.Path, pubsubPullSuffix) {
		http.NotFound(w, r)
		return
	}
	g.pubsubPullCalls.Add(1)
	maxMsgs := pubsubMaxPullMsgs
	var pullReq struct {
		MaxMessages int `json:"maxMessages"`
	}
	if r.Body != nil {
		_ = json.NewDecoder(r.Body).Decode(&pullReq)
	}
	if pullReq.MaxMessages > 0 && pullReq.MaxMessages < maxMsgs {
		maxMsgs = pullReq.MaxMessages
	}
	targetBytes := cfg.PubSubBatchBytes
	if targetBytes <= 0 {
		targetBytes = defaultPubSubBatchBytes
	}
	// Construct receivedMessages up to min(maxMessages, pubsubMaxPullMsgs) and targetBytes.
	// Never nil: a batch too small for one message is an empty list on the
	// wire, not a null a client would have to guard against.
	msgs := []map[string]any{}
	// One generator per cluster a pull names, not one per message.
	generators := map[int]*fakeapiserver.Generator{}
	approxBytes := pubsubBaseOverheadBytes
	for i := 0; i < maxMsgs && approxBytes < targetBytes; i++ {
		seq := g.pubsubSeq.Add(1)
		isNoise := cfg.PubSubNoiseRatio > 0 && float64((seq-1)%pubsubPctBase)/float64(pubsubPctBase) < cfg.PubSubNoiseRatio
		var (
			principal  string
			method     string
			resource   string
			clusterIdx int
		)
		if isNoise {
			principal = pubsubLeasePrincipal
			method = "io.k8s.coordination.v1.leases.update"
			resource = fmt.Sprintf("coordination.k8s.io/v1/namespaces/kube-node-lease/leases/gke-node-%04d", seq%pubsubLeaseModulo)
			clusterIdx = 1 + int(seq-1)%max(cfg.Clusters, 1)
		} else {
			driftSeq := g.pubsubDriftSeq.Add(1) - 1
			clusterIdx = 1 + int(driftSeq)%max(cfg.Clusters, 1)
			// The name and the namespace come from the generator the
			// cluster's own API server uses, so the Deployment a record
			// names is one that cluster serves, whatever defaults apply.
			// A cluster with no Deployments has none to name; index 0 is
			// then a name its API server answers 404 for.
			// The Deployment index is the cluster's place in the pass plus
			// the number of passes: it differs from record to record, and
			// over Clusters * DeploymentsPerCluster records it reaches
			// every Deployment of every cluster one time.
			clusters := max(cfg.Clusters, 1)
			deployIdx := (int(driftSeq)%clusters + int(driftSeq)/clusters) % max(cfg.DeploymentsPerCluster, 1)
			gen, ok := generators[clusterIdx]
			if !ok {
				gen = fakeapiserver.NewGenerator(int64(clusterIdx), cfg.clusterSizes())
				generators[clusterIdx] = gen
			}
			deployment := gen.Deployment(deployIdx)
			principal = pubsubUserPrincipal
			method = "io.k8s.apps.v1.deployments.patch"
			resource = fmt.Sprintf(pubsubDeploymentResourceFormat, deployment.Namespace, deployment.Name)
		}
		padSize := pubsubDefaultPadBytes
		if targetBytes > pubsubLargeBatchCutoff {
			padSize = targetBytes / pubsubLargePadDivisor
			if padSize > pubsubMaxPadBytes {
				padSize = pubsubMaxPadBytes
			}
		}
		auditEntry := map[string]any{
			"insertId":  fmt.Sprintf(pubsubInsertIDFormat, seq),
			"logName":   fmt.Sprintf("projects/%s/logs/cloudaudit.googleapis.com%%2Factivity", cfg.ProjectID),
			"timestamp": time.Now().UTC().Format(time.RFC3339Nano),
			"resource": map[string]any{
				"type": "k8s_cluster",
				"labels": map[string]string{
					"project_id":   cfg.ProjectID,
					"location":     cfg.Location,
					"cluster_name": clusterName(clusterIdx),
				},
			},
			"protoPayload": map[string]any{
				"serviceName":  pubsubAuditServiceName,
				"methodName":   method,
				"resourceName": resource,
				"status":       map[string]any{"code": 0},
				"authenticationInfo": map[string]string{
					"principalEmail": principal,
				},
				"request": map[string]string{
					"patchPayload": strings.Repeat("x", padSize),
				},
			},
		}
		payloadBytes, _ := json.Marshal(auditEntry)
		encoded := base64.StdEncoding.EncodeToString(payloadBytes)
		msgs = append(msgs, map[string]any{
			"ackId": fmt.Sprintf(pubsubAckIDFormat, seq),
			"message": map[string]any{
				"messageId":   fmt.Sprintf(pubsubMessageIDFormat, seq),
				"publishTime": time.Now().UTC().Format(time.RFC3339Nano),
				"data":        encoded,
			},
		})
		approxBytes += len(encoded) + pubsubMsgEnvelopeBytes
	}
	g.writeJSON(w, http.StatusOK, map[string]any{"receivedMessages": msgs})
}

func (g *GCPHandler) ServeCompute(w http.ResponseWriter, r *http.Request) {
	if refuseWrite(w, r) {
		return
	}
	cfg := g.store.Get()
	if strings.Contains(r.URL.Path, "/regions/") {
		g.writeJSON(w, http.StatusOK, map[string]any{
			"name": cfg.Location,
			"quotas": []map[string]any{
				{"metric": "CPUS", "limit": computeCPULimit, "usage": cfg.Clusters * cfg.NodesPerCluster * computeVCPUsPerNode},
				{"metric": "N2_CPUS", "limit": computeCPULimit, "usage": cfg.Clusters * cfg.NodesPerCluster * computeVCPUsPerNode},
				{"metric": "IN_USE_ADDRESSES", "limit": computeIPAddressLimit, "usage": cfg.Clusters * cfg.NodesPerCluster},
			},
		})
		return
	}
	g.writeJSON(w, http.StatusOK, map[string]any{"items": []any{}})
}

func (g *GCPHandler) ServeCRM(w http.ResponseWriter, r *http.Request) {
	if refuseWrite(w, r) {
		return
	}
	cfg := g.store.Get()
	proj := map[string]any{
		"projectId":      cfg.ProjectID,
		"projectNumber":  crmDefaultProjectNumber,
		"name":           cfg.ProjectID,
		"lifecycleState": "ACTIVE",
	}
	if strings.HasSuffix(r.URL.Path, "/projects") {
		g.writeJSON(w, http.StatusOK, map[string]any{"projects": []any{proj}})
		return
	}
	g.writeJSON(w, http.StatusOK, proj)
}

func (g *GCPHandler) ServeObservability(w http.ResponseWriter, r *http.Request) {
	// entries:list and timeSeries:query are reads that the APIs take as POST.
	isPostRead := r.Method == http.MethodPost &&
		(strings.HasSuffix(r.URL.Path, loggingEntriesListSuffix) || strings.HasSuffix(r.URL.Path, monitoringQuerySuffix))
	if !isPostRead && refuseWrite(w, r) {
		return
	}
	if strings.Contains(r.URL.Path, "timeSeries") {
		g.writeJSON(w, http.StatusOK, map[string]any{"timeSeries": []any{}})
		return
	}
	g.writeJSON(w, http.StatusOK, map[string]any{"entries": []any{}})
}

func (g *GCPHandler) ServeTokenEndpoint(w http.ResponseWriter, r *http.Request) {
	// Only the two token exchange paths are served: a token body for
	// /revoke or /tokeninfo would read as a revoke that worked.
	if r.URL.Path != oauth2TokenPath && r.URL.Path != stsTokenPath {
		http.NotFound(w, r)
		return
	}
	// A token exchange is a POST.
	if r.Method != http.MethodPost {
		http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
		return
	}
	g.writeJSON(w, http.StatusOK, map[string]any{
		"access_token": syntheticBearerValue,
		"expires_in":   metadataTokenSeconds,
		"token_type":   "Bearer",
	})
}
