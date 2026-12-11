package taskgate

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nkeys"

	"github.com/gke-labs/kube-agents/a2a/taskcred"
	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

const (
	testTeamPodLog    = "/api/v1/namespaces/team-a/pods/web-0/log"
	testOtherTeamPods = "/api/v1/namespaces/team-b/pods"
)

// signNamespaceCredential signs a credential for testWorker's pod on testClusterID whose
// target has the namespace namespace. taskcred.Mint refuses such a target until the
// release that mints it, so the test writes the claims that Mint writes for a cluster
// target, with the fourth key, and signs them with kp. clusterName is the cluster of
// the target.
func signNamespaceCredential(t *testing.T, kp nkeys.KeyPair, clusterName, namespace string) string {
	t.Helper()
	pub, err := kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	payload, err := json.Marshal(map[string]any{
		"jti": "namespace-gate-test",
		"iat": now.Unix(),
		"iss": pub,
		"sub": "namespacegatetestnonce",
		"aud": string(taskcred.AudienceCredentialProxy),
		"exp": now.Add(testTTL).Unix(),
		"nats": map[string]any{
			"type":    taskcred.TokenType,
			"version": 2,
			"task":    testTask,
			"profile": testProfile,
			"tier":    testTier,
			"pod":     testPod,
			"pod_uid": testPodUID,
			"target":  map[string]string{"project": testProject, "location": testLocation, "cluster": clusterName, "namespace": namespace},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	signed := base64.RawURLEncoding.EncodeToString([]byte(`{"typ":"JWT","alg":"ed25519-nkey"}`)) + "." + base64.RawURLEncoding.EncodeToString(payload)
	signature, err := kp.Sign([]byte(signed))
	if err != nil {
		t.Fatal(err)
	}
	return signed + "." + base64.RawURLEncoding.EncodeToString(signature)
}

// namespaceGateAttrs is a request of testWorker to testClusterID with the method and the
// API path apiPath, and with credential in its header.
func namespaceGateAttrs(t *testing.T, method, apiPath, credential string) k8sapiproxy.AuthorizeAttributes {
	t.Helper()
	attrs := namespaceRuleAttrs(t, method, apiPath)
	attrs.Request.Header.Set(CredentialHeader, credential)
	return attrs
}

// namespaceGate is a gate for testWorker that trusts pub, with the platform namespace
// testPlatformNamespace. Its log lines go to logs.
func namespaceGate(pub string, logs *bytes.Buffer) func(k8sapiproxy.AuthorizeAttributes) error {
	return New(Config{Identities: testIdentities(), SigningKeys: []string{pub}, MaxLifetime: testLifetime, PlatformNamespace: testPlatformNamespace},
		slog.New(slog.NewTextHandler(logs, nil)), nil)
}

// assertGateRefusedByNamespaceRule checks that err is the request rule's refusal, with the
// message that names testTaskNamespace, and that it holds no text of credential.
func assertGateRefusedByNamespaceRule(t *testing.T, err error, credential string) {
	t.Helper()
	var authz *k8sapiproxy.AuthorizeError
	if !errors.As(err, &authz) || authz == nil {
		t.Fatalf("err = %v, want a refusal wrapping an AuthorizeError", err)
	}
	if authz.Reason != testReasonTaskNamespace || authz.Message != testTaskNamespaceMessage {
		t.Errorf("refusal = (%q, %q), want (%q, %q)", authz.Reason, authz.Message, testReasonTaskNamespace, testTaskNamespaceMessage)
	}
	assertNoCredentialText(t, err.Error(), credential)
	assertNoCredentialText(t, authz.Message, credential)
}

// The helper's credential is one that the verifier accepts and reads the namespace from.
// Without this, each refusal below could be a refusal of the credential itself.
func TestTheSignedNamespaceCredentialVerifies(t *testing.T) {
	kp, pub := newTestKey(t)
	credential := signNamespaceCredential(t, kp, testCluster, testTaskNamespace)
	claims, err := taskcred.Verify(credential, []string{pub}, taskcred.AudienceCredentialProxy, time.Now(), testLifetime, taskcred.Skew)
	if err != nil {
		t.Fatalf("Verify: %v", err)
	}
	want := taskcred.Target{Project: testProject, Location: testLocation, Cluster: testCluster, Namespace: testTaskNamespace}
	if claims.Target == nil || *claims.Target != want {
		t.Errorf("target = %+v, want %+v", claims.Target, want)
	}
}

// A credential with a namespace target reads its namespace and the discovery paths, and
// the gate logs the admission as for each worker request.
func TestANamespaceCredentialReadsItsNamespace(t *testing.T) {
	kp, pub := newTestKey(t)
	credential := signNamespaceCredential(t, kp, testCluster, testTaskNamespace)
	for name, c := range map[string]namespaceRuleRequest{
		"a pod list":           {http.MethodGet, testTeamPods},
		"a pod read":           {http.MethodGet, testTeamPod},
		"a watch":              {http.MethodGet, testTeamPods + "?watch=true"},
		"a HEAD of a list":     {http.MethodHead, testTeamPods},
		"a Deployment read":    {http.MethodGet, "/apis/apps/v1/namespaces/team-a/deployments/web"},
		"a log read":           {http.MethodGet, testTeamPodLog},
		"the core discovery":   {http.MethodGet, "/api"},
		"the group discovery":  {http.MethodGet, "/apis"},
		"the version":          {http.MethodGet, "/version"},
		"a group and version":  {http.MethodGet, "/apis/apps/v1"},
		"the OpenAPI document": {http.MethodGet, "/openapi/v3"},
	} {
		t.Run(name, func(t *testing.T) {
			var logs bytes.Buffer
			if err := namespaceGate(pub, &logs)(namespaceGateAttrs(t, c.method, c.path, credential)); err != nil {
				t.Fatalf("%s %s is refused: %v", c.method, c.path, err)
			}
			if !strings.Contains(logs.String(), admittedMessage) {
				t.Errorf("the gate logged no admission: %q", logs.String())
			}
			assertNoCredentialText(t, logs.String(), credential)
		})
	}
}

// The gate refuses each request of a namespace credential that the request rule refuses,
// with the rule's reason and its text, and it logs no admission. The requests are
// examples of the lines of the rule's table; namespacerule_test.go has the cases of
// each line.
func TestANamespaceCredentialIsHeldToTheRequestRule(t *testing.T) {
	kp, pub := newTestKey(t)
	credential := signNamespaceCredential(t, kp, testCluster, testTaskNamespace)
	for name, c := range map[string]namespaceRuleRequest{
		"another namespace":                {http.MethodGet, testOtherTeamPods},
		"a cluster-scoped kind":            {http.MethodGet, testNodes},
		"a list across namespaces":         {http.MethodGet, "/api/v1/pods"},
		"a create in the namespace":        {http.MethodPost, testTeamConfigMaps},
		"a create with a dry run":          {http.MethodPost, testTeamConfigMaps + testDryRunAll},
		"a delete in the namespace":        {http.MethodDelete, testTeamPod},
		"the metrics path":                 {http.MethodGet, "/metrics"},
		"a health path":                    {http.MethodGet, "/readyz"},
		"a POST of a discovery path":       {http.MethodPost, "/apis"},
		"the namespace object":             {http.MethodGet, testTeamNamespace},
		"the list of namespaces":           {http.MethodGet, "/api/v1/namespaces"},
		"an exec":                          {http.MethodGet, testTeamPod + "/exec"},
		"a delete of a watch path":         {http.MethodDelete, "/api/v1/watch/namespaces/team-a/pods"},
		"a path that leaves the namespace": {http.MethodGet, "/api/v1/namespaces/team-a/pods/../../kube-system/secrets"},
	} {
		t.Run(name, func(t *testing.T) {
			var logs bytes.Buffer
			err := namespaceGate(pub, &logs)(namespaceGateAttrs(t, c.method, c.path, credential))
			assertGateRefusedByNamespaceRule(t, err, credential)
			if strings.Contains(logs.String(), admittedMessage) {
				t.Errorf("the gate logged an admission for a refused request: %q", logs.String())
			}
		})
	}
}

// The checks of today come first. A namespace credential for another cluster, for another
// pod, or with a namespace that is no label gets the refusal of that check, and not the
// request rule's, also for a request that the rule admits.
func TestTheChecksOfTheCredentialComeBeforeTheRequestRule(t *testing.T) {
	kp, pub := newTestKey(t)
	var logs bytes.Buffer
	hook := namespaceGate(pub, &logs)

	otherCluster := signNamespaceCredential(t, kp, "cluster-b", testTaskNamespace)
	assertRefused(t, hook(namespaceGateAttrs(t, http.MethodGet, testTeamPods, otherCluster)), ReasonTaskTarget, otherCluster)
	// The same for a request that the rule refuses: the cluster compare decides.
	assertRefused(t, hook(namespaceGateAttrs(t, http.MethodGet, testOtherTeamPods, otherCluster)), ReasonTaskTarget, otherCluster)

	credential := signNamespaceCredential(t, kp, testCluster, testTaskNamespace)
	otherPod := namespaceGateAttrs(t, http.MethodGet, testTeamPods, credential)
	otherPod.Caller.Extra = map[string][]string{podNameExtra: {"auditor-read-other"}, podUIDExtra: {testPodUID}}
	assertRefused(t, hook(otherPod), ReasonTaskCredential, credential)

	for _, namespace := range []string{"Team-A", "team_a", "team-a.", "-team", strings.Repeat("a", 64), "team-a/pods"} {
		bad := signNamespaceCredential(t, kp, testCluster, namespace)
		assertRefused(t, hook(namespaceGateAttrs(t, http.MethodGet, testTeamPods, bad)), ReasonTaskCredential, bad)
	}
	if strings.Contains(logs.String(), admittedMessage) {
		t.Errorf("the gate logged an admission: %q", logs.String())
	}
}

// The log read rule applies to a namespace credential too. A task whose namespace is the
// profile namespace or the platform namespace reads no container log there, and it reads
// the other resources of its namespace.
func TestTheLogReadRuleHoldsANamespaceCredential(t *testing.T) {
	kp, pub := newTestKey(t)
	for _, namespace := range []string{testProfileNamespace, testPlatformNamespace} {
		t.Run(namespace, func(t *testing.T) {
			var logs bytes.Buffer
			hook := namespaceGate(pub, &logs)
			credential := signNamespaceCredential(t, kp, testCluster, namespace)
			pods := "/api/v1/namespaces/" + namespace + "/pods"
			if err := hook(namespaceGateAttrs(t, http.MethodGet, pods, credential)); err != nil {
				t.Fatalf("a pod list in the task's namespace is refused: %v", err)
			}
			err := hook(namespaceGateAttrs(t, http.MethodGet, pods+"/web-0/log", credential))
			var authz *k8sapiproxy.AuthorizeError
			if !errors.As(err, &authz) || authz == nil || authz.Reason != ReasonProfileLogRead {
				t.Fatalf("a log read in %s: err = %v, want the log read rule's refusal", namespace, err)
			}
		})
	}
}

// A credential with a cluster target is not held to the request rule: the rule of today
// applies to it, so it reads another namespace and a cluster-scoped kind.
func TestAClusterCredentialIsNotHeldToTheRequestRule(t *testing.T) {
	kp, pub := newTestKey(t)
	var logs bytes.Buffer
	hook := namespaceGate(pub, &logs)
	credential := mintTest(t, kp, testClaims())
	for _, path := range []string{testTeamPods, testOtherTeamPods, testNodes, "/api/v1/pods", testTeamNamespace} {
		if err := hook(namespaceGateAttrs(t, http.MethodGet, path, credential)); err != nil {
			t.Errorf("GET %s with a cluster credential is refused: %v", path, err)
		}
	}
}

// The request rule comes before the log read rule. A log read in the profile namespace
// with a credential for another namespace gets the request rule's refusal, with the text
// that names the task's namespace, and not the log read rule's.
func TestTheRequestRuleComesBeforeTheLogReadRule(t *testing.T) {
	kp, pub := newTestKey(t)
	var logs bytes.Buffer
	credential := signNamespaceCredential(t, kp, testCluster, testTaskNamespace)
	err := namespaceGate(pub, &logs)(namespaceGateAttrs(t, http.MethodGet, "/api/v1/namespaces/"+testProfileNamespace+"/pods/web-0/log", credential))
	assertGateRefusedByNamespaceRule(t, err, credential)
}
