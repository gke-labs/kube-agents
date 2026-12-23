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

package clusterprofiles

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"net/http"

	"golang.org/x/oauth2"
	"golang.org/x/oauth2/google"
	container "google.golang.org/api/container/v1"
	"google.golang.org/api/googleapi"
	"google.golang.org/api/option"
	"k8s.io/client-go/rest"
)

const (
	// clusterResourceFormat is the GKE Cluster Manager API's name for one
	// cluster. The location segment takes a region or a zone, so one form
	// covers both.
	clusterResourceFormat = "projects/%s/locations/%s/clusters/%s"

	// GKEAuthScope is the scope gke-gcloud-auth-plugin requests. A
	// cloud-platform token is accepted by the GKE control plane as a bearer
	// credential. Exported because a caller that mints its own token source
	// has to ask for the same scope.
	GKEAuthScope = "https://www.googleapis.com/auth/cloud-platform"

	// httpsScheme prefixes the control-plane addresses the GKE API reports,
	// which are bare hosts.
	httpsScheme = "https://"
)

// describeClusterFields is the Google API partial-response mask sent on direct
// Workload Identity cluster describes. It matches watcher_policy.py's
// CLUSTER_FIELDS + CLUSTER_MASTER_AUTH_FIELDS + CLUSTER_NODE_POOL_FIELDS so
// direct describes carry every field clusterprofiles and its callers read. Of
// a node pool it asks for the name alone, which is all the event watcher's
// fleet-shape probe needs to count the pools.
var describeClusterFields = []googleapi.Field{
	"autopilot",
	"controlPlaneEndpointsConfig",
	"currentNodeCount",
	"endpoint",
	"location",
	"name",
	"status",
	"masterAuth/clusterCaCertificate",
	"nodePools/name",
}

// describeClusterViaAPI reads one cluster's control-plane addressing from the
// GKE API.
func describeClusterViaAPI(ctx context.Context, id Identity) (*container.Cluster, error) {
	return describeClusterViaAPIWithOptions(ctx, id)
}

func describeClusterViaAPIWithOptions(ctx context.Context, id Identity, opts ...option.ClientOption) (*container.Cluster, error) {
	svc, err := container.NewService(ctx, opts...)
	if err != nil {
		return nil, fmt.Errorf("GKE API client: %w", err)
	}
	name := fmt.Sprintf(clusterResourceFormat, id.Project, id.Location, id.Cluster)
	cluster, err := svc.Projects.Locations.Clusters.Get(name).Fields(describeClusterFields...).Context(ctx).Do()
	if err != nil {
		return nil, fmt.Errorf("get %s: %w", name, err)
	}
	return cluster, nil
}

// defaultTokenSource mints the credential every reached control plane is
// authenticated with.
func defaultTokenSource(ctx context.Context) (oauth2.TokenSource, error) {
	return google.DefaultTokenSource(ctx, GKEAuthScope)
}

// ClientConfigForIdentity turns a GKE cluster description into a rest.Config
// addressing that cluster's control plane. It carries no credential; the caller
// attaches one with UseGoogleTokenSource.
//
// The DNS endpoint wins wherever the cluster publishes one that accepts
// external traffic, which is the same rule agents/platform/scripts/
// gke_endpoint.py applies when it decides whether to pass --dns-endpoint to
// `gcloud container clusters get-credentials`. Keep the two in step: they exist
// to reach the same control planes, and a cluster whose IP endpoint this pod
// cannot route to is exactly the case the DNS endpoint was added for. One rule
// the Python copy has and this one does not yet: --internal-ip for a cluster
// on this pod's own VPC with a private endpoint and a closed DNS endpoint
// (docs/designs/private-endpoint-selection.md). This function takes
// cluster.Endpoint for that shape -- the public IP when one is enabled, which
// Master Authorized Networks may refuse. Closing the gap needs a describe of
// the host cluster, which this package does not make today. The DNS endpoint needs
// no CA of its own — it terminates on a Google frontend with a WebPKI
// certificate — where the IP endpoint is signed by the cluster's own CA.
//
// A third shape sits between those two. With the IP endpoint disabled
// (ipEndpointsConfig.enabled = false), GKE publishes the DNS hostname in
// cluster.Endpoint whether or not the DNS endpoint allows external traffic.
// That host is the same Google frontend, so the cluster CA signs nothing on
// it and pairing the two fails every request with an x509 error. The shape is
// recognised by string equality of the two API fields — cluster.Endpoint and
// DnsEndpointConfig.Endpoint — not by a domain suffix, and not by
// IpEndpointsConfig.Enabled, the field gcloud keys on: the equality is decided
// on the two values this function would otherwise pair, so it fires exactly
// when the CA would be attached to the DNS host, and should GKE ever stop
// mirroring the hostname into cluster.Endpoint the fall-through is the
// missing-address error below, a cluster skipped and counted, never a config
// that verifies nothing. It takes the DNS host with no CA regardless of
// AllowExternalTraffic: whether the pod can route to it is for the connection
// to find out, as with any address. It needs no MasterAuth either, so a
// cluster in this shape with no CA on record is a config, not an error. An IP
// address in cluster.Endpoint beside a DNS endpoint closed to external
// traffic still takes the IP host and the CA.
//
// An address is required. Returning a config with an empty Host would hand
// rest.Config a relative URL and produce a client that talks to nothing in a
// way no error names.
func ClientConfigForIdentity(cluster *container.Cluster) (*rest.Config, error) {
	if cluster == nil {
		return nil, errors.New("the GKE API returned no cluster")
	}
	if endpoints := cluster.ControlPlaneEndpointsConfig; endpoints != nil && endpoints.DnsEndpointConfig != nil {
		dns := endpoints.DnsEndpointConfig
		if dns.AllowExternalTraffic && dns.Endpoint != "" {
			return &rest.Config{Host: httpsScheme + dns.Endpoint}, nil
		}
		if dns.Endpoint != "" && cluster.Endpoint == dns.Endpoint {
			return &rest.Config{Host: httpsScheme + dns.Endpoint}, nil
		}
	}
	if cluster.Endpoint == "" {
		return nil, errors.New("the cluster publishes neither an externally reachable DNS endpoint nor an IP endpoint")
	}
	if cluster.MasterAuth == nil || cluster.MasterAuth.ClusterCaCertificate == "" {
		return nil, errors.New("the cluster's IP endpoint has no CA certificate to verify it against")
	}
	ca, err := base64.StdEncoding.DecodeString(cluster.MasterAuth.ClusterCaCertificate)
	if err != nil {
		return nil, fmt.Errorf("decode the cluster CA certificate: %w", err)
	}
	return &rest.Config{
		Host:            httpsScheme + cluster.Endpoint,
		TLSClientConfig: rest.TLSClientConfig{CAData: ca},
	}, nil
}

// UseGoogleTokenSource attaches a bearer token minted from this process's
// Google credentials to every request the config makes.
//
// A kubeconfig from `gcloud container clusters get-credentials` would
// authenticate by shelling out to gke-gcloud-auth-plugin. That binary is
// deliberately absent here: the image build refuses to ship credential-aware
// CLIs into the agent's containers (deploy/docker/Dockerfile), concentrating
// them in the credential proxy instead. Rather than widen that boundary, mint
// the token directly — the pod already authenticates to Google as this identity
// via Workload Identity, which is the same identity the plugin would have used.
//
// Only the credential is set. The API server address and CA certificate come
// from ClientConfigForIdentity, and are untouched.
func UseGoogleTokenSource(cfg *rest.Config, ts oauth2.TokenSource) {
	cfg.ExecProvider = nil
	cfg.AuthProvider = nil
	cfg.Wrap(func(rt http.RoundTripper) http.RoundTripper {
		return &oauth2.Transport{Source: ts, Base: rt}
	})
}
