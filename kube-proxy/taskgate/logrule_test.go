package taskgate

import (
	"bytes"
	"errors"
	"log/slog"
	"net/http"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

const (
	// testWorker's ServiceAccount is in testProfileNamespace; testNonWorker's is in
	// testPlatformNamespace.
	testProfileNamespace  = "agents"
	testPlatformNamespace = "kubeagents-system"

	testProfileLog       = "/api/v1/namespaces/agents/pods/auditor-read-x7k2p/log"
	testPlatformLog      = "/api/v1/namespaces/kubeagents-system/pods/platform-agent-0/log"
	testOtherLog         = "/api/v1/namespaces/default/pods/web-0/log"
	testProfilePods      = "/api/v1/namespaces/agents/pods"
	testProfilePod       = "/api/v1/namespaces/agents/pods/auditor-read-x7k2p"
	testPodNamedLog      = "/api/v1/namespaces/agents/pods/log"
	testLongerNamespace  = "/api/v1/namespaces/agents-2/pods/web-0/log"
	testNoNamespaceLog   = "/api/v1/pods/web-0/log"
	testOtherResourceLog = "/apis/apps/v1/namespaces/agents/deployments/web/log"
)

// logRuleGate is a gate with the platform namespace platform, a credential for testWorker
// on testClusterID, and the buffer its log lines go to.
func logRuleGate(t *testing.T, platform string) (func(k8sapiproxy.AuthorizeAttributes) error, string, *bytes.Buffer) {
	t.Helper()
	kp, pub := newTestKey(t)
	var logs bytes.Buffer
	hook := New(Config{Identities: testIdentities(), SigningKeys: []string{pub}, MaxLifetime: testLifetime, PlatformNamespace: platform},
		slog.New(slog.NewJSONHandler(&logs, nil)), nil)
	return hook, mintTest(t, kp, testClaims()), &logs
}

// assertLogReadRefused checks err is the log read rule's refusal with the fixed message
// want, and that no part of the credential is in it.
func assertLogReadRefused(t *testing.T, err error, want, credential string) {
	t.Helper()
	var authz *k8sapiproxy.AuthorizeError
	if !errors.As(err, &authz) || authz == nil {
		t.Fatalf("err = %v, want a refusal wrapping an AuthorizeError", err)
	}
	if authz.Reason != ReasonProfileLogRead || authz.Message != want {
		t.Errorf("refusal = (%q, %q), want (%q, %q)", authz.Reason, authz.Message, ReasonProfileLogRead, want)
	}
	if len(err.Error()) > detailLimit {
		t.Errorf("detail is %d bytes, want at most %d", len(err.Error()), detailLimit)
	}
	assertNoCredentialText(t, err.Error(), credential)
	assertNoCredentialText(t, authz.Message, credential)
}

// A worker with its task's credential, on its task's cluster: a read of the log subresource
// of pods in the profile namespace or the platform namespace is refused, and a
// refused read logs no admission.
func TestWorkerLogReadInTheProfileOrPlatformNamespaceIsRefused(t *testing.T) {
	for name, path := range map[string]string{
		"the profile namespace":                      testProfileLog,
		"the platform namespace":                     testPlatformLog,
		"a follow in the profile namespace":          testProfileLog + "?follow=true",
		"one container in the platform namespace":    testPlatformLog + "?container=agent&tailLines=10",
		"the subresource in another case":            strings.TrimSuffix(testProfileLog, "log") + "Log",
		"the resource in another case":               strings.Replace(testProfileLog, "/pods/", "/Pods/", 1),
		"a log request that names no namespace":      testNoNamespaceLog,
		"a namespace that is not a namespace name":   strings.Replace(testOtherLog, "/default/", "/Default/", 1),
		"a previous container in the profile's pods": testProfileLog + "?previous=true",
	} {
		t.Run(name, func(t *testing.T) {
			hook, credential, logs := logRuleGate(t, testPlatformNamespace)
			err := hook(testAttrsFor(path, testWorker, testClusterID, testExtra(), credential))
			assertLogReadRefused(t, err, messageLogNamespace, credential)
			if strings.Contains(logs.String(), admittedMessage) {
				t.Errorf("a refused log read logged an admission: %s", logs.String())
			}
		})
	}
}

// The rule holds no other read of the worker: a log read in another namespace, and a
// read in either of the two namespaces that is not a log read.
func TestWorkerReadsOutsideTheLogRulePass(t *testing.T) {
	for name, path := range map[string]string{
		"a log read in another namespace":              testOtherLog,
		"a log read in a namespace with a longer name": testLongerNamespace,
		"a pod list in the profile namespace":          testProfilePods,
		"a pod list in the platform namespace":         "/api/v1/namespaces/kubeagents-system/pods",
		"a pod read in the profile namespace":          testProfilePod,
		"a pod named log in the profile namespace":     testPodNamedLog,
		"a log subresource outside the core pods":      testOtherResourceLog,
	} {
		t.Run(name, func(t *testing.T) {
			hook, credential, _ := logRuleGate(t, testPlatformNamespace)
			if err := hook(testAttrsFor(path, testWorker, testClusterID, testExtra(), credential)); err != nil {
				t.Errorf("refused: %v", err)
			}
		})
	}
}

// When the gate cannot name the platform namespace, each worker log read is refused,
// in each namespace, and a read that is not a log read passes.
func TestWorkerLogReadIsRefusedWhenTheNamespacesHaveNoName(t *testing.T) {
	hook, credential, _ := logRuleGate(t, "")
	for _, path := range []string{testOtherLog, testProfileLog, testPlatformLog} {
		err := hook(testAttrsFor(path, testWorker, testClusterID, testExtra(), credential))
		assertLogReadRefused(t, err, messageLogNamespacesUnknown, credential)
	}
	if err := hook(testAttrsFor(testProfilePods, testWorker, testClusterID, testExtra(), credential)); err != nil {
		t.Errorf("a pod list with no platform namespace set is refused: %v", err)
	}
}

// A request with no API classification is refused for a worker: the rule cannot read it.
func TestWorkerRequestWithNoClassificationIsRefused(t *testing.T) {
	hook, credential, _ := logRuleGate(t, testPlatformNamespace)
	attrs := testAttrsFor(testOtherLog, testWorker, testClusterID, testExtra(), credential)
	attrs.RequestInfo = nil
	assertLogReadRefused(t, hook(attrs), messageLogNamespacesUnknown, credential)
}

// The rule is the worker's: a caller the identity map does not name is not held to it.
func TestNonWorkerLogReadPasses(t *testing.T) {
	hook, _, _ := logRuleGate(t, testPlatformNamespace)
	for _, path := range []string{testProfileLog, testPlatformLog} {
		if err := hook(testAttrsFor(path, testNonWorker, testClusterID, nil)); err != nil {
			t.Errorf("a caller outside the identity map is refused %s: %v", path, err)
		}
	}
}

// The task credential comes first: a worker's log read without one gets the credential's
// refusal, not the log rule's.
func TestWorkerLogReadWithoutACredentialGetsTheCredentialRefusal(t *testing.T) {
	hook, _, _ := logRuleGate(t, testPlatformNamespace)
	assertRefused(t, hook(testAttrsFor(testProfileLog, testWorker, testClusterID, testExtra())), ReasonTaskCredential)
}

func TestWorkerNamespace(t *testing.T) {
	for username, want := range map[string]string{
		testWorker:                               testProfileNamespace,
		testNonWorker:                            testPlatformNamespace,
		"system:serviceaccount:agents":           "",
		"system:serviceaccount:agents:a:b":       "",
		"system:serviceaccount::auditor-read":    "",
		"system:serviceaccount:Agents:auditor":   "",
		"system:serviceaccount:agents.x:auditor": "",
		"system:node:agents:worker":              "",
		"":                                       "",
	} {
		if got := workerNamespace(username); got != want {
			t.Errorf("workerNamespace(%q) = %q, want %q", username, got, want)
		}
	}
}

func TestParsePlatformNamespace(t *testing.T) {
	for raw, want := range map[string]string{
		testPlatformNamespace:                   testPlatformNamespace,
		" " + testPlatformNamespace + "\n":      testPlatformNamespace,
		"":                                      "",
		"  ":                                    "",
		"Kube-System":                           "",
		"a,b":                                   "",
		"-agents":                               "",
		strings.Repeat("a", 64):                 "",
		strings.Repeat("a", 63):                 strings.Repeat("a", 63),
		testPlatformNamespace + "\nkube-system": "",
	} {
		if got := ParsePlatformNamespace(raw); got != want {
			t.Errorf("ParsePlatformNamespace(%q) = %q, want %q", raw, got, want)
		}
	}
}

// LoadConfig reads the platform namespace when the map names a worker; an unset or
// malformed one is not a startup error, and FromConfig warns exactly once.
func TestLoadConfigPlatformNamespace(t *testing.T) {
	base := map[string]string{IdentitiesEnv: testIdentityMap, ProfileAudienceEnv: testAudience}
	for raw, want := range map[string]string{testPlatformNamespace: testPlatformNamespace, " agents ": "agents", "": "", "Not A Name": ""} {
		env := map[string]string{PlatformNamespaceEnv: raw}
		for k, v := range base {
			env[k] = v
		}
		cfg, err := LoadConfig(envOf(env))
		if err != nil || cfg == nil || cfg.PlatformNamespace != want {
			t.Errorf("LoadConfig with %s=%q = %+v, %v; want the platform namespace %q", PlatformNamespaceEnv, raw, cfg, err, want)
		}
	}

	_, pub := newTestKey(t)
	for platform, warns := range map[string]bool{"": true, testPlatformNamespace: false} {
		var logs bytes.Buffer
		FromConfig(Config{Identities: testIdentities(), SigningKeys: []string{pub}, PlatformNamespace: platform}, slog.New(slog.NewTextHandler(&logs, nil)))
		if got := strings.Count(logs.String(), noPlatformNamespaceWarning) == 1; got != warns {
			t.Errorf("FromConfig with the platform namespace %q: warned = %v, want %v (%s)", platform, got, warns, logs.String())
		}
	}
}

// logRuleHandler is the proxy's handler with the gate, in the policy mode the operator
// renders, with its upstream, its audit sink and a credential for testWorker.
func logRuleHandler(t *testing.T) (http.Handler, *testUpstream, *testAudit, string) {
	t.Helper()
	kp, pub := newTestKey(t)
	upstream, audit := &testUpstream{}, &testAudit{}
	h, err := k8sapiproxy.NewHandler(k8sapiproxy.Config{
		Authenticator: testAuthenticator{},
		Upstream:      upstream,
		Policy:        k8sapiproxy.Policy{Mode: k8sapiproxy.ModeReadOnlyWithDryRun, RedactSecrets: true},
		Audit:         audit,
		Logger:        slog.New(slog.DiscardHandler),
		Authorize: New(Config{Identities: testIdentities(), SigningKeys: []string{pub}, MaxLifetime: testLifetime, PlatformNamespace: testPlatformNamespace},
			slog.New(slog.DiscardHandler), nil),
		ExtraCallerHeaders: CallerHeaders(),
		DefaultClusterID:   k8sapiproxy.InClusterID,
	})
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}
	return h, upstream, audit, mintTest(t, kp, testClaims())
}

// Through the proxy's handler: the requests of a worker in the two namespaces that are
// not the log subresource of a pod and name a pod's or a node's proxy subresource, or
// have an empty path segment, reach no upstream. The handler's route check and its
// policy answer them; the rule holds the log subresource.
func TestHandlerForwardsNoProxySubresourceAndNoEmptySegmentOfAWorker(t *testing.T) {
	h, upstream, _, credential := logRuleHandler(t)
	for name, path := range map[string]string{
		"an empty segment before the subresource": strings.TrimSuffix(testProfileLog, "/log") + "//log",
		"the proxy subresource of a pod":          testProfilePod + "/proxy/containerLogs",
		"the proxy subresource of a node":         "/api/v1/nodes/node-1/proxy/containerLogs/" + testProfileNamespace + "/auditor-read-x7k2p/worker",
	} {
		if rec := serveAs(h, testWorker, path, credential); rec.Code == http.StatusOK {
			t.Errorf("%s: status %d, want a refusal", name, rec.Code)
		}
	}
	if sent := upstream.sent(); len(sent) != 0 {
		t.Errorf("%d of these requests reached the upstream", len(sent))
	}
}

// Through the proxy's handler, with the policy mode the operator renders: a worker's log
// read in the profile namespace or the platform namespace gets 403 and reaches no
// upstream, the audit record has the rule's reason, and a log read in another namespace
// is forwarded.
func TestHandlerHoldsAWorkerLogReadToTheLogRule(t *testing.T) {
	h, upstream, audit, credential := logRuleHandler(t)

	for _, path := range []string{testProfileLog, testPlatformLog, testProfileLog + "?follow=true"} {
		rec := serveAs(h, testWorker, path, credential)
		if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), messageLogNamespace) {
			t.Errorf("%s: status %d, body %q; want 403 with the rule's message", path, rec.Code, rec.Body.String())
		}
		if ev := audit.last(t); ev.Reason != ReasonProfileLogRead {
			t.Errorf("%s: audit reason %q, want %q", path, ev.Reason, ReasonProfileLogRead)
		}
		assertNoCredentialText(t, rec.Body.String(), credential)
	}
	if sent := upstream.sent(); len(sent) != 0 {
		t.Fatalf("%d refused log reads reached the upstream", len(sent))
	}

	if rec := serveAs(h, testWorker, testOtherLog, credential); rec.Code != http.StatusOK {
		t.Errorf("a log read in another namespace: status %d, body %q; want 200", rec.Code, rec.Body.String())
	}
	if rec := serveAs(h, testNonWorker, testPlatformLog); rec.Code != http.StatusOK {
		t.Errorf("a log read by a caller outside the identity map: status %d, body %q; want 200", rec.Code, rec.Body.String())
	}
	if sent := upstream.sent(); len(sent) != 2 {
		t.Errorf("%d requests reached the upstream, want the 2 admitted log reads", len(sent))
	}
}
