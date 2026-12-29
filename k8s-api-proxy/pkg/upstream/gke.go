package upstream

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
)

const (
	gkeClusterPrefix = "gke_"
	gkeIDSeparator   = "_"
	// maxClusterResponse bounds a Container API cluster description.
	maxClusterResponse     = 4 << 20
	initialDiscoverBufSize = 2 << 10
	maxPooledDiscoverBytes = 64 << 10
	// minDomainLen is the shortest domain prefix accepted before ":" in a domain-scoped
	// GKE project ID (^([a-z0-9][a-z0-9.-]*[a-z0-9]:)?[a-z0-9-]+\z).
	minDomainLen     = 2
	gkeProjectsPath  = "/v1/projects/"
	gkeLocationsPath = "/locations/"
	gkeClustersPath  = "/clusters/"
	// gkeClusterFieldsQuery asks the Container API for only the endpoint and
	// CA fields selectEndpoint reads, omitting nodePools so clusters with
	// hundreds of node pools stay well under maxClusterResponse.
	gkeClusterFieldsQuery = "?fields=endpoint,masterAuth/clusterCaCertificate,controlPlaneEndpointsConfig"
)

var discoverBufPool = sync.Pool{
	New: func() any {
		b := new(bytes.Buffer)
		b.Grow(initialDiscoverBufSize)
		return b
	},
}

type gkeCluster struct {
	project, location, name string
}

func isLowerAlnum(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= '0' && b <= '9')
}

func isValidGKESegment(s string) bool {
	if len(s) == 0 {
		return false
	}
	for i := 0; i < len(s); i++ {
		b := s[i]
		if !isLowerAlnum(b) && b != '-' {
			return false
		}
	}
	return true
}

// isValidGKEProject matches ^([a-z0-9][a-z0-9.-]*[a-z0-9]:)?[a-z0-9-]+\z, accepting a project
// ID optionally scoped by a domain (example.com:project), as k8sapiproxy's cluster ID
// validation does.
func isValidGKEProject(s string) bool {
	if colon := strings.IndexByte(s, ':'); colon >= 0 {
		domain := s[:colon]
		if len(domain) < minDomainLen || !isLowerAlnum(domain[0]) || !isLowerAlnum(domain[len(domain)-1]) {
			return false
		}
		for i := 1; i < len(domain)-1; i++ {
			b := domain[i]
			if !isLowerAlnum(b) && b != '.' && b != '-' {
				return false
			}
		}
		return isValidGKESegment(s[colon+1:])
	}
	return isValidGKESegment(s)
}

// parseGKEClusterID splits a kubeconfig context name of the form gke_PROJECT_LOCATION_NAME.
func parseGKEClusterID(clusterID string) (gkeCluster, error) {
	rest, ok := strings.CutPrefix(clusterID, gkeClusterPrefix)
	if !ok {
		return gkeCluster{}, fmt.Errorf("%q is not a gke_PROJECT_LOCATION_NAME cluster ID", clusterID)
	}
	project, afterProject, ok := strings.Cut(rest, gkeIDSeparator)
	if !ok {
		return gkeCluster{}, fmt.Errorf("%q is not a gke_PROJECT_LOCATION_NAME cluster ID", clusterID)
	}
	location, name, ok := strings.Cut(afterProject, gkeIDSeparator)
	if !ok || !isValidGKEProject(project) || !isValidGKESegment(location) || !isValidGKESegment(name) {
		return gkeCluster{}, fmt.Errorf("%q is not a gke_PROJECT_LOCATION_NAME cluster ID", clusterID)
	}
	return gkeCluster{project: project, location: location, name: name}, nil
}

// clusterDescription holds the fields of a Container API Cluster that choose its endpoint.
type clusterDescription struct {
	Endpoint   string `json:"endpoint"`
	MasterAuth struct {
		ClusterCACertificate string `json:"clusterCaCertificate"`
	} `json:"masterAuth"`
	ControlPlaneEndpointsConfig struct {
		DNSEndpointConfig struct {
			Endpoint             string `json:"endpoint"`
			AllowExternalTraffic *bool  `json:"allowExternalTraffic"`
		} `json:"dnsEndpointConfig"`
		IPEndpointsConfig *struct {
			Enabled *bool `json:"enabled"`
		} `json:"ipEndpointsConfig"`
	} `json:"controlPlaneEndpointsConfig"`
}

type endpoint struct {
	host string
	// dns is a DNS endpoint, whose certificate is publicly trusted.
	dns    bool
	caData []byte
}

func (t *Transport) discover(ctx context.Context, c gkeCluster) (endpoint, error) {
	// url.PathEscape returns its input without allocating when no byte needs escaping.
	u := t.containerAPIURL + gkeProjectsPath + url.PathEscape(c.project) +
		gkeLocationsPath + url.PathEscape(c.location) +
		gkeClustersPath + url.PathEscape(c.name) +
		gkeClusterFieldsQuery
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return endpoint{}, err
	}
	if t.userAgent != "" {
		req.Header.Set(userAgentHeader, t.userAgent)
	}
	resp, err := t.discovery.Do(req)
	if err != nil {
		return endpoint{}, fmt.Errorf("describe: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return endpoint{}, fmt.Errorf("describe: Container API answered %d", resp.StatusCode)
	}
	buf := discoverBufPool.Get().(*bytes.Buffer)
	buf.Reset()
	defer func() {
		if buf.Cap() <= maxPooledDiscoverBytes {
			buf.Reset()
			discoverBufPool.Put(buf)
		}
	}()
	if _, err := buf.ReadFrom(io.LimitReader(resp.Body, maxClusterResponse)); err != nil {
		return endpoint{}, fmt.Errorf("describe: %w", err)
	}
	var desc clusterDescription
	if err := json.Unmarshal(buf.Bytes(), &desc); err != nil {
		return endpoint{}, fmt.Errorf("describe: %w", err)
	}
	return selectEndpoint(desc)
}

// selectEndpoint picks the endpoint gcloud container clusters get-credentials would write,
// following rules 1, 2 and 4 of docs/designs/private-endpoint-selection.md: the DNS endpoint
// when it accepts external traffic or the IP endpoints are off, otherwise the cluster's
// endpoint with its CA. Rule 3, the private endpoint on the proxy's own network, needs facts
// about the proxy's cluster and is not applied.
func selectEndpoint(desc clusterDescription) (endpoint, error) {
	dns := desc.ControlPlaneEndpointsConfig.DNSEndpointConfig
	ip := desc.ControlPlaneEndpointsConfig.IPEndpointsConfig
	ipOff := ip != nil && (ip.Enabled == nil || !*ip.Enabled)
	if dns.Endpoint != "" && dns.AllowExternalTraffic != nil && *dns.AllowExternalTraffic {
		return endpoint{host: dns.Endpoint, dns: true}, nil
	}
	if ipOff {
		if dns.Endpoint == "" {
			return endpoint{}, errors.New("IP endpoints are off and there is no DNS endpoint")
		}
		return endpoint{host: dns.Endpoint, dns: true}, nil
	}
	if desc.Endpoint == "" {
		return endpoint{}, errors.New("the cluster reports no endpoint")
	}
	ca, err := base64.StdEncoding.DecodeString(desc.MasterAuth.ClusterCACertificate)
	if err != nil || len(ca) == 0 {
		// An IP endpoint's certificate is signed by the cluster's own CA; without it the
		// control plane cannot be verified.
		return endpoint{}, errors.New("the cluster reports no usable CA certificate for its IP endpoint")
	}
	return endpoint{host: desc.Endpoint, caData: ca}, nil
}
