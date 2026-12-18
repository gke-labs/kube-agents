package proxyserver

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"encoding/json"
	"encoding/pem"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

// What Agent Substrate's public guides say of an actor JWT and of the issuer that serves
// its keys (docs/guides/actor-jwts.md), and of the egress rule that injects one
// (docs/guides/egress-credential-injection.md).
const (
	agentSubstrateDir        = examplesDir + "/agent-substrate"
	agentSubstrateManifest   = agentSubstrateDir + "/proxy.yaml"
	agentSubstrateRules      = agentSubstrateDir + "/egress-policy-rules.yaml"
	agentSubstrateAXGateway  = agentSubstrateDir + "/ax-gateway.yaml"
	agentSubstrateKubeconfig = agentSubstrateDir + "/actor-kubeconfig.yaml"
	agentSubstrateReadme     = agentSubstrateDir + "/README.md"

	// The issuer serves its key set at this path under its URL.
	substrateKeySetPath = "/openid/v1/jwks"
	substrateECKeyID    = "9XGqai5pBy8t4HsHIxcu68X4_e4fOg7MYyKYMHc7WPA"
	substrateRSAKeyID   = "rsa-pool-key"
	// The private claims: the actor's under one dotted key, a worker's under another.
	substrateActorClaim  = "actor.ate.dev"
	substrateWorkerClaim = "worker-for-actor.ate.dev"
	substrateActorSub    = "actor/"
	substrateWorkerSub   = "worker-for-actor/"
	// nbf is five minutes before iat.
	substrateNotBeforeSkew = 5 * time.Minute
	// The lifetime an egress rule may ask for, in seconds, and the one the tokens here have.
	substrateMinTTLSeconds = 300
	substrateMaxTTLSeconds = 3600
	substrateTokenTTL      = 15 * time.Minute
	// How long ago an expired token was issued, and how long ago it expired: well past the
	// proxy's clock leeway.
	substrateExpiredIssuedAgo = 2 * time.Hour
	substrateExpiredAgo       = time.Hour

	// An atespace the example's --jwt-allowed-partitions does not list.
	substrateUnlisted   = "team-unlisted"
	substrateAgent1     = "agent-1"
	substrateAgent2     = "agent-2"
	substrateUIDA1      = "4f9c3a1e-8d2b-4c77-9e0a-6b5f1d2c3e4a"
	substrateUIDA2      = "0b1d6f52-3a94-4e0c-8a61-2f7c9d5e4b3a"
	substrateUIDB1      = "c2a7e9d4-5b18-4f63-9d2e-7a8b6c5d4e3f"
	substrateUIDB2      = "e8f1a2b3-6c4d-4a5e-b7f8-9a0b1c2d3e4f"
	substrateOtherAud   = "https://api.example.com"
	substrateThumbprint = "x5t#S256"
	// The header an egress rule replaces, and the prefix it puts before the token.
	substrateRuleHeader = "Authorization"
	substrateRulePrefix = "Bearer "
	substrateClusterDNS = ".svc.cluster.local"
	substrateHTTPSPort  = 443
	substrateScheme     = "https://"
	// How long the test waits for two requests that must not share a fetch to both reach
	// the upstream. It elapses only when the test fails.
	substrateArrivalTimeout = 30 * time.Second
	substrateArrivalBuffer  = 8
	// The cache test needs two admitted atespaces.
	substrateMinAtespaces = 2
	// What an admitted actor's authority rests on in the manifest.
	substrateKindRoleBinding    = "RoleBinding"
	substrateKindServiceAccount = "ServiceAccount"
	substrateKindClusterRole    = "ClusterRole"
	substrateViewRole           = "view"
	substrateBindingKindSuffix  = "Binding"
	substrateRoleKindSuffix     = "Role"
	substrateJSONMessageKey     = "msg"
	substrateAuditStatusKey     = "status_code"
	substrateAuditUIDKey        = "caller_uid"
	substrateAuditPartKey       = "caller_partition"
	substrateAuditAuthnKey      = "caller_authenticator"
	// Where Substrate's egress gateway runs and the label of its pods
	// (docs/guides/egress-credential-injection.md), under the label Kubernetes gives a
	// namespace for its name.
	substrateNamespaceNameLabel = "kubernetes.io/metadata.name"
	substrateGatewayNamespace   = "ate-system"
	substrateGatewayLabel       = "app"
	substrateGatewayLabelValue  = "atenet-egress"
	// The signer of the issuer's serving certificate (docs/guides/actor-jwts.md) and the
	// selector Substrate's manifests/ate-install/ate-controller.yaml mounts its trust
	// bundle with.
	substrateIssuerSigner     = "servicedns.podcert.ate.dev/identity"
	substrateBundleLabel      = "podcert.ate.dev/canarying"
	substrateBundleLabelValue = "live"
	// The policy type under which a NetworkPolicy's ingress rules isolate its pods.
	substratePolicyTypeIngress = "Ingress"
)

// substrateLocalFlags are the flags whose values name the cluster the example runs in: the
// issuer's and the upstream's URL and the files that reach them. The test points them at
// its own servers; every other argument is the manifest's, unchanged.
var substrateLocalFlags = []string{jwtIssuerFlag, jwtCAFileFlag, upstreamURLFlag, upstreamTokenFileFlag, upstreamCAFileFlag}

// substrateReadmeFlags are the flags, beside the --jwt-* ones, that the example's README
// lists with the value the manifest passes.
var substrateReadmeFlags = []string{authModeFlag, partitionByCallerFlag, maxInFlightPerCallerFlag, maxLongRunningPerCallerFlag}

// substrateIssuer stands in for Substrate's identity provider: it serves the discovery
// document and the key set over TLS, with an ES256 and an RS256 key in the pool, and signs
// tokens with either. served counts the requests its server got.
type substrateIssuer struct {
	t       *testing.T
	srv     *httptest.Server
	signers map[jose.SignatureAlgorithm]jose.Signer
	caFile  string
	seq     atomic.Int64
	served  atomic.Int32
}

func newSubstrateIssuer(t *testing.T) *substrateIssuer {
	t.Helper()
	ecKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	rsaKey, err := rsa.GenerateKey(rand.Reader, testAlgRSABits)
	if err != nil {
		t.Fatal(err)
	}
	is := &substrateIssuer{t: t, signers: map[jose.SignatureAlgorithm]jose.Signer{}}
	for _, k := range []struct {
		alg jose.SignatureAlgorithm
		kid string
		key any
	}{
		{jose.ES256, substrateECKeyID, ecKey},
		{jose.RS256, substrateRSAKeyID, rsaKey},
	} {
		signer, err := jose.NewSigner(jose.SigningKey{Algorithm: k.alg, Key: k.key},
			(&jose.SignerOptions{}).WithType("JWT").WithHeader(jose.HeaderKey("kid"), k.kid))
		if err != nil {
			t.Fatal(err)
		}
		is.signers[k.alg] = signer
	}
	keySet := jose.JSONWebKeySet{Keys: []jose.JSONWebKey{
		{Key: &ecKey.PublicKey, KeyID: substrateECKeyID, Algorithm: string(jose.ES256), Use: "sig"},
		{Key: &rsaKey.PublicKey, KeyID: substrateRSAKeyID, Algorithm: string(jose.RS256), Use: "sig"},
	}}
	is.srv = httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		is.served.Add(1)
		w.Header().Set("Content-Type", testContentJSON)
		switch r.URL.Path {
		case testJWTMetadataPath:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"issuer":                                is.srv.URL,
				"jwks_uri":                              is.srv.URL + substrateKeySetPath,
				"response_types_supported":              []string{"id_token"},
				"subject_types_supported":               []string{"public"},
				"id_token_signing_alg_values_supported": []string{string(jose.ES256), string(jose.RS256)},
				"claims_supported":                      []string{"iss", "sub", "aud", "exp", "nbf", "iat", "jti", substrateActorClaim, substrateWorkerClaim, "cnf"},
			})
		case substrateKeySetPath:
			_ = json.NewEncoder(w).Encode(keySet)
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(is.srv.Close)
	is.caFile = writeServerCA(t, is.srv)
	return is
}

// writeServerCA writes the certificate srv presents to a file and returns its path.
func writeServerCA(t *testing.T, srv *httptest.Server) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "ca.crt")
	block := &pem.Block{Type: testPEMCertificate, Bytes: srv.Certificate().Raw}
	if err := os.WriteFile(path, pem.EncodeToMemory(block), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// actorClaims are the claims of the JWT Substrate mints for the actor name in atespace,
// for audience: aud is an array, nbf precedes iat, and the actor's atespace, name and UID
// sit in one object under a key that itself holds dots.
func (is *substrateIssuer) actorClaims(audience, atespace, name, uid string) map[string]any {
	now := time.Now()
	return map[string]any{
		"iss": is.srv.URL,
		"sub": substrateActorSub + atespace + "/" + name,
		"aud": []string{audience},
		"exp": now.Add(substrateTokenTTL).Unix(),
		"nbf": now.Add(-substrateNotBeforeSkew).Unix(),
		"iat": now.Unix(),
		"jti": fmt.Sprintf("token-%d", is.seq.Add(1)),
		substrateActorClaim: map[string]any{
			"atespace":  atespace,
			"actorName": name,
			"actorUID":  uid,
		},
	}
}

func (is *substrateIssuer) sign(alg jose.SignatureAlgorithm, claims map[string]any) string {
	is.t.Helper()
	raw, err := jwt.Signed(is.signers[alg]).Claims(claims).Serialize()
	if err != nil {
		is.t.Fatal(err)
	}
	return raw
}

// substrateUpstream is the API server behind the proxy. Every answer differs, so a
// response shows which upstream call produced it. While hold is set, a request waits in
// the handler after announcing itself, so a test can see two requests in flight at once.
type substrateUpstream struct {
	srv    *httptest.Server
	caFile string
	calls  atomic.Int32
	hold   atomic.Pointer[substrateHold]
	mu     sync.Mutex
	authz  []string
}

type substrateHold struct {
	arrived chan struct{}
	release chan struct{}
}

func newSubstrateUpstream(t *testing.T) *substrateUpstream {
	t.Helper()
	u := &substrateUpstream{}
	u.srv = httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := u.calls.Add(1)
		u.mu.Lock()
		u.authz = append(u.authz, r.Header.Get(substrateRuleHeader))
		u.mu.Unlock()
		if hold := u.hold.Load(); hold != nil {
			hold.arrived <- struct{}{}
			<-hold.release
		}
		w.Header().Set("Content-Type", testContentJSON)
		_, _ = fmt.Fprintf(w, `{"kind":"PodList","apiVersion":"v1","metadata":{"resourceVersion":"%d"},"items":[]}`, n)
	}))
	t.Cleanup(u.srv.Close)
	u.caFile = writeServerCA(t, u.srv)
	return u
}

func (u *substrateUpstream) seen() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	return slices.Clone(u.authz)
}

// substrateProxy is the handler the binary builds from the example's arguments, between
// an issuer and an upstream that stand in for Substrate's and the cluster's.
type substrateProxy struct {
	t        *testing.T
	h        http.Handler
	is       *substrateIssuer
	up       *substrateUpstream
	logs     *lockedBuffer
	audience string
	// Two of the atespaces the example's --jwt-allowed-partitions admits.
	teamA, teamB string
	// The example's --max-in-flight-per-caller, --max-long-running-per-caller and
	// --max-in-flight.
	maxInFlightPerCaller, maxLongRunningPerCaller, maxInFlight int
}

// agentSubstrateContainer returns the documents of the example's manifest, and the pod
// and the one container in it that run the proxy.
func agentSubstrateContainer(t *testing.T) ([]exampleObject, examplePodSpec, exampleContainer) {
	t.Helper()
	objects := exampleObjects(t, agentSubstrateManifest)
	pods := proxyPods(objects)
	if len(pods) != 1 || len(pods[0].proxyContainers()) != 1 {
		t.Fatalf("%s: want one workload with one container running the proxy, got %d workloads", agentSubstrateManifest, len(pods))
	}
	return objects, pods[0], pods[0].proxyContainers()[0]
}

// agentSubstrateWorkload returns the one document among objects whose pod template runs
// the proxy: its namespace and its pods' labels are what the manifest's other objects name.
func agentSubstrateWorkload(t *testing.T, objects []exampleObject) exampleObject {
	t.Helper()
	var workloads []exampleObject
	for _, object := range objects {
		if len(object.Spec.Template.Spec.proxyContainers()) > 0 {
			workloads = append(workloads, object)
		}
	}
	if len(workloads) != 1 {
		t.Fatalf("%s: %d workloads run the proxy from a pod template, want one", agentSubstrateManifest, len(workloads))
	}
	return workloads[0]
}

// newSubstrateProxy builds the handler as the binary does, from the container args in the
// example's manifest. Only substrateLocalFlags are given other values.
func newSubstrateProxy(t *testing.T) *substrateProxy {
	t.Helper()
	clearHostEnv(t)
	_, _, container := agentSubstrateContainer(t)
	for _, variable := range container.Env {
		t.Setenv(variable.Name, variable.Value)
	}
	is := newSubstrateIssuer(t)
	up := newSubstrateUpstream(t)
	local := map[string]string{
		jwtIssuerFlag:         is.srv.URL,
		jwtCAFileFlag:         is.caFile,
		upstreamURLFlag:       up.srv.URL,
		upstreamTokenFileFlag: writeTokenFile(t, testUpstreamToken),
		upstreamCAFileFlag:    up.caFile,
	}
	if got := slices.Sorted(maps.Keys(local)); !slices.Equal(got, slices.Sorted(slices.Values(substrateLocalFlags))) {
		t.Fatalf("the test replaces %q, want exactly %q", got, substrateLocalFlags)
	}
	args := make([]string, 0, len(container.Args))
	replaced := 0
	for _, arg := range container.Args {
		if value, ok := local[flagName(arg)]; ok {
			arg = exampleFlagPrefix + flagName(arg) + exampleFlagValueSep + value
			replaced++
		}
		args = append(args, arg)
	}
	if replaced != len(local) {
		t.Fatalf("%s sets %d of the flags %q, want each once", agentSubstrateManifest, replaced, substrateLocalFlags)
	}

	var cfg proxyConfig
	flags := flag.NewFlagSet(binaryName, flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	if err := parseFlags(flags, args, &cfg); err != nil {
		t.Fatalf("parseFlags(%q): %v", args, err)
	}
	loadEnvOnlyConfig(&cfg)
	mode, err := k8sapiproxy.ParseMode(cfg.modeRaw)
	if err != nil {
		t.Fatal(err)
	}
	logs := &lockedBuffer{}
	h, err := buildHandler(context.Background(), cfg, mode, slog.New(slog.NewJSONHandler(logs, nil)), k8sapiproxy.NewMetrics(), nil)
	if err != nil {
		t.Fatalf("the binary does not start with the example's arguments: %v", err)
	}
	audiences := splitList(cfg.jwtAudiences)
	if len(audiences) != 1 {
		t.Fatalf("--jwt-audiences=%q, want the one audience the egress rule asks for", cfg.jwtAudiences)
	}
	atespaces := splitList(cfg.jwtAllowedPartitions)
	if len(atespaces) < substrateMinAtespaces || slices.Contains(atespaces, substrateUnlisted) {
		t.Fatalf("--jwt-allowed-partitions=%q, want at least %d atespaces and not %q", cfg.jwtAllowedPartitions, substrateMinAtespaces, substrateUnlisted)
	}
	return &substrateProxy{
		t: t, h: h, is: is, up: up, logs: logs, audience: audiences[0], teamA: atespaces[0], teamB: atespaces[1],
		maxInFlightPerCaller: cfg.maxInFlightPerCaller, maxLongRunningPerCaller: cfg.maxLongRunningPerCaller, maxInFlight: cfg.maxInFlight,
	}
}

// actorToken is the ES256 token Substrate mints for an actor, for the proxy's audience.
func (p *substrateProxy) actorToken(atespace, name, uid string) string {
	return p.is.sign(jose.ES256, p.is.actorClaims(p.audience, atespace, name, uid))
}

// get sends one request through the proxy with bearer as its token.
func (p *substrateProxy) get(path, bearer string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodGet, path, nil)
	req.Header.Set(substrateRuleHeader, substrateRulePrefix+bearer)
	rec := httptest.NewRecorder()
	p.h.ServeHTTP(rec, req)
	return rec
}

// auditRecords are the audit records the proxy wrote for the caller named username.
func (p *substrateProxy) auditRecords(username string) []map[string]any {
	p.t.Helper()
	var records []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(p.logs.String()), "\n") {
		if line == "" {
			continue
		}
		var record map[string]any
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			p.t.Fatalf("log line %q is not JSON: %v", line, err)
		}
		if record[substrateJSONMessageKey] == testAuditMessage && record[testAuditKeyUsername] == username {
			records = append(records, record)
		}
	}
	return records
}

// The proxy admits an Agent Substrate actor token by configuration alone: built from the
// arguments in examples/agent-substrate/proxy.yaml, it verifies the token Substrate's
// guides describe against the issuer's discovery document and key set, names the caller
// from the token's sub and its actor.ate.dev object, and refuses the tokens the guides
// say a relying party must refuse, an actor of an atespace the example does not list, and
// the placeholder an actor itself sends.
func TestProxyAdmitsAgentSubstrateActorTokenByConfigurationAlone(t *testing.T) {
	p := newSubstrateProxy(t)

	// Before the proxy has fetched anything: a request to the issuer here would be one a
	// refused token caused.
	t.Run("an RS256 token is refused before any key set fetch", func(t *testing.T) {
		token := p.is.sign(jose.RS256, p.is.actorClaims(p.audience, p.teamA, substrateAgent1, substrateUIDA1))
		if rec := p.get(testPodsPath, token); rec.Code != http.StatusUnauthorized {
			t.Errorf("code = %d, want 401; body = %s", rec.Code, rec.Body.String())
		}
		if got := p.is.served.Load(); got != 0 {
			t.Errorf("the issuer served %d requests for a token signed with an algorithm that is not accepted, want none", got)
		}
	})

	t.Run("the placeholder an actor sends is refused", func(t *testing.T) {
		kubeconfigs := exampleObjects(t, agentSubstrateKubeconfig)
		if len(kubeconfigs) != 1 || len(kubeconfigs[0].Users) != 1 {
			t.Fatalf("%s: want one kubeconfig with one user", agentSubstrateKubeconfig)
		}
		if rec := p.get(testPodsPath, kubeconfigs[0].Users[0].User.Token); rec.Code != http.StatusUnauthorized {
			t.Errorf("code = %d, want 401; body = %s", rec.Code, rec.Body.String())
		}
		if got := p.is.served.Load(); got != 0 {
			t.Errorf("the issuer served %d requests for a token that is not a JWT, want none", got)
		}
	})
	if got := p.up.calls.Load(); got != 0 {
		t.Fatalf("upstream calls = %d after refused callers, want 0", got)
	}

	t.Run("an actor token is admitted as the actor it names", func(t *testing.T) {
		token := p.actorToken(p.teamA, substrateAgent1, substrateUIDA1)
		rec := p.get(testPodsPath, token)
		if rec.Code != http.StatusOK || p.up.calls.Load() != 1 {
			t.Fatalf("code = %d, upstream calls = %d; want 200 and 1; body = %s", rec.Code, p.up.calls.Load(), rec.Body.String())
		}
		username := substrateActorSub + p.teamA + "/" + substrateAgent1
		records := p.auditRecords(username)
		if len(records) != 1 {
			t.Fatalf("audit records for %q = %d, want 1; logs = %s", username, len(records), p.logs.String())
		}
		for key, want := range map[string]any{
			substrateAuditUIDKey:    substrateUIDA1,
			substrateAuditPartKey:   p.teamA,
			substrateAuditAuthnKey:  authModeJWT,
			substrateAuditStatusKey: float64(http.StatusOK),
		} {
			if got := records[0][key]; got != want {
				t.Errorf("audit record %s = %v, want %v", key, got, want)
			}
		}
		// The upstream gets the proxy's credential, never the actor's token.
		if got, want := p.up.seen(), []string{substrateRulePrefix + testUpstreamToken}; !slices.Equal(got, want) {
			t.Errorf("upstream Authorization headers = %q, want %q", got, want)
		}
		if strings.Contains(p.logs.String(), token) || strings.Contains(p.logs.String(), token[strings.LastIndex(token, ".")+1:]) {
			t.Error("logs carry the actor's token")
		}
	})

	// A token bound to a client certificate carries cnf. The proxy does not check the
	// binding: such a token is admitted as a bearer token.
	t.Run("a token carrying cnf is admitted as a bearer token", func(t *testing.T) {
		claims := p.is.actorClaims(p.audience, p.teamA, substrateAgent2, substrateUIDA2)
		claims["cnf"] = map[string]any{substrateThumbprint: "unchecked"}
		if rec := p.get(testPodsPath, p.is.sign(jose.ES256, claims)); rec.Code != http.StatusOK {
			t.Errorf("code = %d, want 200; body = %s", rec.Code, rec.Body.String())
		}
	})

	calls, served := p.up.calls.Load(), p.is.served.Load()
	worker := func(keepActorClaim bool) map[string]any {
		claims := p.is.actorClaims(p.audience, p.teamA, substrateAgent1, substrateUIDA1)
		claims["sub"] = substrateWorkerSub + p.teamA + "/" + substrateAgent1
		claims[substrateWorkerClaim] = claims[substrateActorClaim]
		if !keepActorClaim {
			delete(claims, substrateActorClaim)
		}
		return claims
	}
	otherAudience := p.is.actorClaims(substrateOtherAud, p.teamA, substrateAgent1, substrateUIDA1)
	expired := p.is.actorClaims(p.audience, p.teamA, substrateAgent1, substrateUIDA1)
	now := time.Now()
	expired["iat"] = now.Add(-substrateExpiredIssuedAgo).Unix()
	expired["nbf"] = now.Add(-substrateExpiredIssuedAgo - substrateNotBeforeSkew).Unix()
	expired["exp"] = now.Add(-substrateExpiredAgo).Unix()
	noActorClaim := p.is.actorClaims(p.audience, p.teamA, substrateAgent1, substrateUIDA1)
	delete(noActorClaim, substrateActorClaim)
	for _, tc := range []struct {
		name   string
		claims map[string]any
	}{
		// Signed by the same key, as Substrate signs a worker's tokens.
		{"a worker-for-actor token is refused", worker(false)},
		// The subject rule alone: this one has everything else an actor's token has.
		{"a worker-for-actor token that also carries the actor's claims is refused", worker(true)},
		{"a token for another audience is refused", otherAudience},
		{"an expired token is refused", expired},
		{"a token without the actor.ate.dev object is refused", noActorClaim},
		// Whoever writes an atespace's egress policy can ask for this audience, so the
		// audience admits nobody by itself: the atespace must be listed.
		{"an actor of an atespace that is not listed is refused", p.is.actorClaims(p.audience, substrateUnlisted, substrateAgent1, substrateUIDB2)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if rec := p.get(testPodsPath, p.is.sign(jose.ES256, tc.claims)); rec.Code != http.StatusUnauthorized {
				t.Errorf("code = %d, want 401; body = %s", rec.Code, rec.Body.String())
			}
		})
	}
	if got := p.up.calls.Load(); got != calls {
		t.Errorf("upstream calls = %d after refused tokens, want %d: none may reach the upstream", got, calls)
	}
	// Each named the key the proxy already holds, so none needed the issuer either.
	if got := p.is.served.Load(); got != served {
		t.Errorf("the issuer served %d requests for refused tokens, want none", got-served)
	}
}

// With the example's --partition-by-caller=partition, actors in different atespaces never
// share a cached response or an in-flight fetch, and actors in one atespace share the
// cache. The cached read is a discovery document, which the example's arguments cache.
func TestAgentSubstrateActorsShareResponsesOnlyWithinAnAtespace(t *testing.T) {
	p := newSubstrateProxy(t)
	tokenA1 := p.actorToken(p.teamA, substrateAgent1, substrateUIDA1)
	tokenB1 := p.actorToken(p.teamB, substrateAgent1, substrateUIDB1)

	firstA := p.get(testDiscoveryPath, tokenA1)
	if firstA.Code != http.StatusOK || p.up.calls.Load() != 1 {
		t.Fatalf("team-a first read: code = %d, upstream calls = %d; want 200 and 1; body = %s", firstA.Code, p.up.calls.Load(), firstA.Body.String())
	}
	firstB := p.get(testDiscoveryPath, tokenB1)
	if firstB.Code != http.StatusOK {
		t.Fatalf("team-b first read: code = %d, body = %s", firstB.Code, firstB.Body.String())
	}
	if got := p.up.calls.Load(); got != 2 {
		t.Errorf("upstream calls after team-b's first read = %d, want 2: it must not be served team-a's response", got)
	}
	if firstB.Header().Get("Cache-Status") == testCacheHit || firstB.Body.String() == firstA.Body.String() {
		t.Errorf("team-b got team-a's cached response (Cache-Status %q, body %s)", firstB.Header().Get("Cache-Status"), firstB.Body.String())
	}

	// Another actor of each atespace is answered from that atespace's entry.
	for _, tc := range []struct {
		name, token, wantBody string
	}{
		{"another team-a actor", p.actorToken(p.teamA, substrateAgent2, substrateUIDA2), firstA.Body.String()},
		{"another team-b actor", p.actorToken(p.teamB, substrateAgent2, substrateUIDB2), firstB.Body.String()},
	} {
		rec := p.get(testDiscoveryPath, tc.token)
		if rec.Code != http.StatusOK || rec.Header().Get("Cache-Status") != testCacheHit || rec.Body.String() != tc.wantBody {
			t.Errorf("%s: code = %d, Cache-Status = %q, body = %s; want 200, a hit, and body %s",
				tc.name, rec.Code, rec.Header().Get("Cache-Status"), rec.Body.String(), tc.wantBody)
		}
	}
	if got := p.up.calls.Load(); got != 2 {
		t.Errorf("upstream calls = %d, want 2: one per atespace", got)
	}

	// In flight at once: the upstream holds each request until both have arrived, which
	// they do only if neither waits on the other's fetch.
	hold := &substrateHold{arrived: make(chan struct{}, substrateArrivalBuffer), release: make(chan struct{})}
	p.up.hold.Store(hold)
	release := sync.OnceFunc(func() { close(hold.release) })
	var inFlight sync.WaitGroup
	defer inFlight.Wait()
	defer release()
	tokens := []string{tokenA1, tokenB1}
	recs := make([]*httptest.ResponseRecorder, len(tokens))
	for i, token := range tokens {
		inFlight.Go(func() { recs[i] = p.get(testPodsPath, token) })
	}
	timeout := time.After(substrateArrivalTimeout)
	for range tokens {
		select {
		case <-hold.arrived:
		case <-timeout:
			t.Fatal("the upstream did not get one request per atespace: two atespaces shared a fetch")
		}
	}
	release()
	inFlight.Wait()
	p.up.hold.Store(nil)
	if recs[0].Code != http.StatusOK || recs[1].Code != http.StatusOK {
		t.Fatalf("codes = %d and %d, want 200 for both", recs[0].Code, recs[1].Code)
	}
	if recs[0].Body.String() == recs[1].Body.String() {
		t.Errorf("two atespaces got one response: %s", recs[0].Body.String())
	}
}

// substrateEgressRule holds what these tests read of an Agent Substrate EgressRule.
type substrateEgressRule struct {
	HTTPS *struct {
		Hostnames []string `json:"hostnames"`
		Effects   struct {
			ReplaceHeaders []struct {
				Header   string `json:"header"`
				Prefix   string `json:"prefix"`
				ActorJWT *struct {
					Audiences         []string `json:"audiences"`
					ExpirationSeconds int      `json:"expirationSeconds"`
				} `json:"actorJwt"`
			} `json:"replaceHeaders"`
		} `json:"effects"`
	} `json:"https"`
}

// substrateRuleFile is either file that holds the rule: the rules of a Substrate
// EgressPolicy, which carry no atespace, or an AX Gateway, whose metadata.atespace is the
// atespace of every task that binds it.
type substrateRuleFile struct {
	Metadata struct {
		Atespace string `json:"atespace"`
	} `json:"metadata"`
	Rules []substrateEgressRule `json:"rules"`
	Spec  struct {
		Egress []substrateEgressRule `json:"egress"`
	} `json:"spec"`
}

// rules are the file's rules, in whichever form it holds them.
func (f substrateRuleFile) rules() []substrateEgressRule {
	return slices.Concat(f.Rules, f.Spec.Egress)
}

// substrateRuleDocument decodes the one document in path.
func substrateRuleDocument(t *testing.T, path string) substrateRuleFile {
	t.Helper()
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = f.Close() }()
	decoder := utilyaml.NewYAMLOrJSONDecoder(f, exampleDecodeBuffer)
	var file substrateRuleFile
	if err := decoder.Decode(&file); err != nil {
		t.Fatalf("%s: %v", path, err)
	}
	var extra substrateRuleFile
	if err := decoder.Decode(&extra); !errors.Is(err, io.EOF) {
		t.Fatalf("%s holds more than one document", path)
	}
	return file
}

// substrateRBACObject holds what the consistency test reads of the manifest's RBAC.
type substrateRBACObject struct {
	Kind     string `json:"kind"`
	Metadata struct {
		Name      string `json:"name"`
		Namespace string `json:"namespace"`
	} `json:"metadata"`
	RoleRef struct {
		Kind string `json:"kind"`
		Name string `json:"name"`
	} `json:"roleRef"`
	Subjects []struct {
		Kind      string `json:"kind"`
		Name      string `json:"name"`
		Namespace string `json:"namespace"`
	} `json:"subjects"`
}

func substrateRBACObjects(t *testing.T, path string) []substrateRBACObject {
	t.Helper()
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = f.Close() }()
	decoder := utilyaml.NewYAMLOrJSONDecoder(f, exampleDecodeBuffer)
	var objects []substrateRBACObject
	for {
		var object substrateRBACObject
		if err := decoder.Decode(&object); err != nil {
			if errors.Is(err, io.EOF) {
				return objects
			}
			t.Fatalf("%s: %v", path, err)
		}
		objects = append(objects, object)
	}
}

// checkSubstrateSelectors fails unless the Service and the NetworkPolicy are in the
// workload's namespace and select its pods by labels alone, the NetworkPolicy isolates
// ingress, and its one ingress rule admits one source, the pods of Substrate's egress
// gateway by namespace and by pod label together, on the proxy's serving port alone.
func checkSubstrateSelectors(t *testing.T, objects []exampleObject, workload exampleObject, container exampleContainer, port int) {
	t.Helper()
	labels := workload.Spec.Template.Metadata.Labels
	if len(labels) == 0 {
		t.Fatalf("%s: the proxy's pod template has no labels", agentSubstrateManifest)
	}
	services, policies := 0, 0
	for _, object := range objects {
		switch object.Kind {
		case exampleKindService:
			services++
			selects := maps.EqualFunc(object.Spec.Selector, labels, func(got any, want string) bool { return got == want })
			if object.Metadata.Namespace != workload.Metadata.Namespace || !selects {
				t.Errorf("Service %s/%s selects %v, want the proxy's pods %v in %s",
					object.Metadata.Namespace, object.Metadata.Name, object.Spec.Selector, labels, workload.Metadata.Namespace)
			}
		case exampleKindPolicy:
			policies++
			if object.Metadata.Namespace != workload.Metadata.Namespace {
				t.Errorf("NetworkPolicy namespace = %q, want the proxy's, %q", object.Metadata.Namespace, workload.Metadata.Namespace)
			}
			if selector := object.Spec.PodSelector; !selector.selectsExactly(labels) {
				t.Errorf("NetworkPolicy podSelector = %+v, want the proxy's pod labels %v and no expression", selector, labels)
			}
			// Without Ingress among its types the policy does not isolate ingress at all.
			if !slices.Contains(object.Spec.PolicyTypes, substratePolicyTypeIngress) {
				t.Errorf("NetworkPolicy policyTypes = %q, want %q among them", object.Spec.PolicyTypes, substratePolicyTypeIngress)
			}
			if len(object.Spec.Ingress) != 1 {
				t.Errorf("NetworkPolicy holds %d ingress rules, want one", len(object.Spec.Ingress))
				continue
			}
			rule := object.Spec.Ingress[0]
			if len(rule.Ports) != 1 || container.port(rule.Ports[0].Port) != port || rule.Ports[0].EndPort != nil {
				t.Errorf("the ingress rule admits ports %+v, want only the proxy's serving port %d, with no endPort", rule.Ports, port)
			}
			// A rule with no from admits every source.
			if len(rule.From) != 1 {
				t.Errorf("the ingress rule names %d sources, want one", len(rule.From))
				continue
			}
			// Both selectors in one entry: a namespace selector alone admits every pod of
			// the namespace, a pod selector alone the labelled pods of the proxy's own.
			source := rule.From[0]
			wantNamespace := map[string]string{substrateNamespaceNameLabel: substrateGatewayNamespace}
			if selector := source.NamespaceSelector; !selector.selectsExactly(wantNamespace) {
				t.Errorf("the ingress rule's namespaceSelector = %+v, want %v and no expression", selector, wantNamespace)
			}
			wantPods := map[string]string{substrateGatewayLabel: substrateGatewayLabelValue}
			if selector := source.PodSelector; !selector.selectsExactly(wantPods) {
				t.Errorf("the ingress rule's podSelector = %+v, want %v and no expression", selector, wantPods)
			}
		}
	}
	if services != 1 || policies != 1 {
		t.Errorf("%s holds %d Services and %d NetworkPolicies, want one of each", agentSubstrateManifest, services, policies)
	}
}

// checkSubstrateIssuerBundle fails unless the file --jwt-ca-file names is written by one
// ClusterTrustBundle projection, of the issuer's signer, with the label selector
// Substrate's own controller uses. Without a label selector the projection matches no
// bundle.
func checkSubstrateIssuerBundle(t *testing.T, cfg proxyConfig, pod examplePodSpec, container exampleContainer) {
	t.Helper()
	volumeName, file, ok := container.mountedFile(cfg.jwtCAFile)
	if !ok {
		t.Fatalf("--jwt-ca-file=%q is under no volumeMount", cfg.jwtCAFile)
	}
	index := slices.IndexFunc(pod.Volumes, func(volume exampleVolume) bool { return volume.Name == volumeName })
	if index < 0 || len(pod.Volumes[index].Projected.Sources) != 1 || pod.Volumes[index].Projected.Sources[0].ClusterTrustBundle == nil {
		t.Fatalf("volume %q, which holds --jwt-ca-file, is not one clusterTrustBundle projection", volumeName)
	}
	bundle := pod.Volumes[index].Projected.Sources[0].ClusterTrustBundle
	if bundle.SignerName != substrateIssuerSigner || bundle.Path != file {
		t.Errorf("the trust bundle projection writes %q for signer %q, want %q for %q", bundle.Path, bundle.SignerName, file, substrateIssuerSigner)
	}
	want := map[string]string{substrateBundleLabel: substrateBundleLabelValue}
	if selector := bundle.LabelSelector; !selector.selectsExactly(want) {
		t.Errorf("the trust bundle projection's labelSelector = %+v, want %v and no expression", selector, want)
	}
}

// What an admitted actor's authority rests on in the example, as the binary parses it and
// as the manifest grants it: only a sub that starts with actor/ is admitted, and only from
// the listed atespaces; the proxy runs in a mode that forwards no write, with Secret
// redaction on; the proxy's ServiceAccount, as which every actor's request goes upstream,
// is the one its pod template names and is bound to the view ClusterRole by one
// RoleBinding in one namespace, with no ClusterRoleBinding and no Role of the example's
// own; the NetworkPolicy admits only the egress gateway's pods, on the serving port; and
// the issuer's roots come from the trust bundle of the issuer's signer.
func TestAgentSubstrateExampleAuthority(t *testing.T) {
	objects, pod, container := agentSubstrateContainer(t)
	cfg := startContainer(t, container)

	if cfg.jwtRequiredSubPrefix != substrateActorSub {
		t.Errorf("--jwt-required-sub-prefix=%q, want exactly %q", cfg.jwtRequiredSubPrefix, substrateActorSub)
	}
	if len(splitList(cfg.jwtAllowedPartitions)) == 0 {
		t.Error("--jwt-allowed-partitions is not set: every atespace on the install would be admitted")
	}
	mode, err := k8sapiproxy.ParseMode(cfg.modeRaw)
	if err != nil {
		t.Fatal(err)
	}
	if mode != k8sapiproxy.ModeReadOnly && mode != k8sapiproxy.ModeReadOnlyWithDryRun {
		t.Errorf("the binary would run in mode %q, want one that forwards no write", mode)
	}
	if !cfg.redactSecrets {
		t.Error("Secret redaction is turned off")
	}

	var bindings, accounts []substrateRBACObject
	for _, object := range substrateRBACObjects(t, agentSubstrateManifest) {
		switch {
		case object.Kind == substrateKindRoleBinding:
			bindings = append(bindings, object)
		case object.Kind == substrateKindServiceAccount:
			accounts = append(accounts, object)
		case strings.HasSuffix(object.Kind, substrateBindingKindSuffix), strings.HasSuffix(object.Kind, substrateRoleKindSuffix):
			t.Errorf("%s holds a %s %q, want one RoleBinding and no other RBAC object", agentSubstrateManifest, object.Kind, object.Metadata.Name)
		}
	}
	if len(bindings) != 1 || len(accounts) != 1 {
		t.Fatalf("%s holds %d RoleBindings and %d ServiceAccounts, want one of each", agentSubstrateManifest, len(bindings), len(accounts))
	}
	binding, account := bindings[0], accounts[0]
	if binding.RoleRef.Kind != substrateKindClusterRole || binding.RoleRef.Name != substrateViewRole {
		t.Errorf("the RoleBinding grants %s %q, want %s %q", binding.RoleRef.Kind, binding.RoleRef.Name, substrateKindClusterRole, substrateViewRole)
	}
	if binding.Metadata.Namespace == "" {
		t.Error("the RoleBinding names no namespace")
	}
	if len(binding.Subjects) != 1 || binding.Subjects[0].Kind != substrateKindServiceAccount ||
		binding.Subjects[0].Name != account.Metadata.Name || binding.Subjects[0].Namespace != account.Metadata.Namespace {
		t.Errorf("the RoleBinding's subjects = %+v, want only the proxy's ServiceAccount %s/%s", binding.Subjects, account.Metadata.Namespace, account.Metadata.Name)
	}
	// The pod runs as the account the RoleBinding names, not as another the test did not read.
	workload := agentSubstrateWorkload(t, objects)
	if pod.ServiceAccountName != account.Metadata.Name || workload.Metadata.Namespace != account.Metadata.Namespace {
		t.Errorf("the pod runs as ServiceAccount %s/%s, want the one the RoleBinding names, %s/%s",
			workload.Metadata.Namespace, pod.ServiceAccountName, account.Metadata.Namespace, account.Metadata.Name)
	}

	checkSubstrateSelectors(t, objects, workload, container, servingPort(t, cfg))
	checkSubstrateIssuerBundle(t, cfg, pod, container)
}

// The Agent Substrate manifest mounts every file its flags name, probes the binary's
// health path, and uses one port for the listener, the container, the probes, the
// Service's target and the NetworkPolicy.
func TestAgentSubstrateManifestWiring(t *testing.T) {
	objects, pod, container := agentSubstrateContainer(t)
	checkManifestWiring(t, agentSubstrateManifest, objects, pod, container)
}

// The Agent Substrate example names the Service the same way in the kubeconfig, in both
// forms of the egress rule and in the token's audience, puts the AX Gateway in an atespace
// the proxy admits, mounts every file its flags name, and its README lists the caller
// and per-caller limit arguments exactly as the manifest passes them.
func TestAgentSubstrateExampleIsConsistent(t *testing.T) {
	objects, pod, container := agentSubstrateContainer(t)
	cfg := startContainer(t, container)
	checkMountedFiles(t, container.Args, pod, container)

	if cfg.authMode != authModeJWT || cfg.jwtSignatureAlgorithms != string(jose.ES256) || cfg.partitionByCaller != partitionByPartition {
		t.Errorf("--auth-mode=%q --jwt-signature-algorithms=%q --partition-by-caller=%q, want jwt callers with ES256 tokens, partitioned",
			cfg.authMode, cfg.jwtSignatureAlgorithms, cfg.partitionByCaller)
	}

	var host string
	for _, object := range objects {
		if object.Kind != exampleKindService || len(object.Spec.Ports) != 1 {
			continue
		}
		host = object.Metadata.Name + "." + object.Metadata.Namespace + substrateClusterDNS
		port := object.Spec.Ports[0]
		if port.Port != substrateHTTPSPort {
			t.Errorf("Service port = %d, want %d: the rule and the kubeconfig name no port", port.Port, substrateHTTPSPort)
		}
		if want := fmt.Sprintf(":%d", container.port(port.TargetPort)); !strings.HasSuffix(cfg.listenAddr, want) {
			t.Errorf("--listen-addr=%q, want the Service's target port %s", cfg.listenAddr, want)
		}
	}
	if host == "" {
		t.Fatalf("%s holds no Service with one port", agentSubstrateManifest)
	}
	audiences := splitList(cfg.jwtAudiences)

	kubeconfigs := exampleObjects(t, agentSubstrateKubeconfig)
	if len(kubeconfigs) != 1 || len(kubeconfigs[0].Clusters) != 1 || len(kubeconfigs[0].Users) != 1 {
		t.Fatalf("%s: want one kubeconfig with one cluster and one user", agentSubstrateKubeconfig)
	}
	if got, want := kubeconfigs[0].Clusters[0].Cluster.Server, substrateScheme+host; got != want {
		t.Errorf("kubeconfig server = %q, want %q", got, want)
	}
	if got := kubeconfigs[0].Users[0].User.Token; got != examplePlaceholder {
		t.Errorf("kubeconfig token = %q, want %q", got, examplePlaceholder)
	}

	// AX's manifest guide: metadata.atespace is a resource's atespace, and a bound Gateway
	// must exist in the task's atespace. So a task that binds this Gateway is an actor of
	// the Gateway's atespace, which the proxy must list or it answers that actor 401.
	if atespace := substrateRuleDocument(t, agentSubstrateAXGateway).Metadata.Atespace; !slices.Contains(splitList(cfg.jwtAllowedPartitions), atespace) {
		t.Errorf("%s: metadata.atespace = %q, which is not in --jwt-allowed-partitions %q", agentSubstrateAXGateway, atespace, cfg.jwtAllowedPartitions)
	}

	for _, path := range []string{agentSubstrateRules, agentSubstrateAXGateway} {
		rules := substrateRuleDocument(t, path).rules()
		if len(rules) != 1 || rules[0].HTTPS == nil {
			t.Errorf("%s: want one https rule, got %d rules", path, len(rules))
			continue
		}
		rule := rules[0].HTTPS
		if !slices.Equal(rule.Hostnames, []string{host}) {
			t.Errorf("%s: hostnames = %q, want the Service name %q", path, rule.Hostnames, host)
		}
		if len(rule.Effects.ReplaceHeaders) != 1 || rule.Effects.ReplaceHeaders[0].ActorJWT == nil {
			t.Errorf("%s: want one replaceHeaders entry that sets actorJwt", path)
			continue
		}
		entry := rule.Effects.ReplaceHeaders[0]
		if entry.Header != substrateRuleHeader || entry.Prefix != substrateRulePrefix {
			t.Errorf("%s: header = %q, prefix = %q; want %q and %q", path, entry.Header, entry.Prefix, substrateRuleHeader, substrateRulePrefix)
		}
		if len(entry.ActorJWT.Audiences) == 0 {
			t.Errorf("%s: the rule asks for no audience", path)
		}
		for _, audience := range entry.ActorJWT.Audiences {
			if !slices.Contains(audiences, audience) {
				t.Errorf("%s: audience %q is not in --jwt-audiences %q", path, audience, cfg.jwtAudiences)
			}
		}
		if ttl := entry.ActorJWT.ExpirationSeconds; ttl < substrateMinTTLSeconds || ttl > substrateMaxTTLSeconds {
			t.Errorf("%s: expirationSeconds = %d, want %d to %d", path, ttl, substrateMinTTLSeconds, substrateMaxTTLSeconds)
		}
	}

	readme, err := os.ReadFile(agentSubstrateReadme)
	if err != nil {
		t.Fatal(err)
	}
	listed := 0
	for _, arg := range container.Args {
		name := flagName(arg)
		if !slices.Contains(substrateReadmeFlags, name) && !strings.HasPrefix(name, exampleJWTFlagPrefix) {
			continue
		}
		listed++
		if !strings.Contains(string(readme), "`"+arg+"`") {
			t.Errorf("%s does not list the manifest's argument %s", agentSubstrateReadme, arg)
		}
	}
	if listed == 0 {
		t.Errorf("%s passes no caller argument", agentSubstrateManifest)
	}
}
