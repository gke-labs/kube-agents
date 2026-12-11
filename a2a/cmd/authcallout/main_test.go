package main

import (
	"io"
	"log/slog"
	"os"
	"regexp"
	"strings"
	"testing"

	"github.com/nats-io/nkeys"
	"k8s.io/client-go/rest"
)

// setRequiredEnv sets every variable run reads before the reserved principal
// list, so the list is the first thing that can refuse, and the two the worker
// key check reads after it, so a test that gets past the list reaches the
// in-cluster config.
func setRequiredEnv(t *testing.T) {
	t.Helper()
	kp, err := nkeys.CreateAccount()
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}
	seed, _ := kp.Seed()
	t.Setenv(envNamespace, "kubeagents-system")
	t.Setenv(envAuthMapName, "agent-a2a-authmap")
	t.Setenv(envAuthMapShards, "1")
	t.Setenv(envAudience, "kube-agents-bus")
	t.Setenv(envIssuerSeed, string(seed))
	t.Setenv(envPodName, "agent-a2a-callout-7d9c-abcde")
	t.Setenv(envPeerSelector, "app=agent-a2a-callout")
}

// The callout refuses to start without the static principal names: missing,
// empty, or malformed. Each refusal names the variable, so the log says why
// the pod is crash-looping.
func TestTheCalloutRefusesToStartWithoutReservedPrincipals(t *testing.T) {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	cases := map[string]*string{
		"missing":   nil,
		"empty":     ptr(""),
		"malformed": ptr("gateway,,web"),
	}
	for name, value := range cases {
		t.Run(name, func(t *testing.T) {
			setRequiredEnv(t)
			t.Setenv("KUBERNETES_SERVICE_HOST", "")
			if value == nil {
				// t.Setenv first so the original value is restored after.
				t.Setenv(envReservedPrincipals, "")
				if err := os.Unsetenv(envReservedPrincipals); err != nil {
					t.Fatalf("Unsetenv: %v", err)
				}
			} else {
				t.Setenv(envReservedPrincipals, *value)
			}
			err := run(log)
			if err == nil || !strings.Contains(err.Error(), envReservedPrincipals) {
				t.Fatalf("run() = %v, want a refusal naming %s", err, envReservedPrincipals)
			}
		})
	}
}

// With the list present the guard lets startup carry on, to the in-cluster
// config a test process does not have. That is the control: the refusals above
// are the list, not an earlier variable this test forgot to set.
//
// The service host is blanked so the in-cluster config fails even when the
// test itself runs in a pod; otherwise run would go on to serve and watch.
func TestTheCalloutStartsPastTheGuardWithReservedPrincipals(t *testing.T) {
	setRequiredEnv(t)
	t.Setenv("KUBERNETES_SERVICE_HOST", "")
	t.Setenv(envReservedPrincipals, "callout,gateway,bridge,seed,web,console,sys")
	// run reads the addressee list next; set so the control reaches the
	// in-cluster config.
	t.Setenv(envReservedAddressees, "platform")
	err := run(slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err == nil {
		t.Fatal("run() succeeded outside a cluster")
	}
	if strings.Contains(err.Error(), envReservedPrincipals) {
		t.Fatalf("a well-formed list was refused: %v", err)
	}
	if !strings.Contains(err.Error(), "in-cluster config") {
		t.Fatalf("run() stopped somewhere other than the in-cluster config: %v", err)
	}
}

func ptr(s string) *string { return &s }

// The callout refuses to start without the shard count, or with one that is
// not a count: a guess of one would watch one name and serve part of a map.
func TestTheCalloutRefusesToStartWithoutAShardCount(t *testing.T) {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	cases := map[string]*string{
		"missing": nil,
		"empty":   ptr(""),
		"zero":    ptr("0"),
		"words":   ptr("two"),
	}
	for name, value := range cases {
		t.Run(name, func(t *testing.T) {
			setRequiredEnv(t)
			t.Setenv("KUBERNETES_SERVICE_HOST", "")
			t.Setenv(envReservedPrincipals, "callout,gateway,bridge,seed,web,console,sys")
			t.Setenv(envReservedAddressees, "platform")
			if value == nil {
				t.Setenv(envAuthMapShards, "")
				if err := os.Unsetenv(envAuthMapShards); err != nil {
					t.Fatalf("Unsetenv: %v", err)
				}
			} else {
				t.Setenv(envAuthMapShards, *value)
			}
			err := run(log)
			if err == nil || !strings.Contains(err.Error(), envAuthMapShards) {
				t.Fatalf("run() = %v, want a refusal naming %s", err, envAuthMapShards)
			}
		})
	}
}

// The callout refuses to start without its own pod name or without the
// selector of the callout's pods: with neither it cannot tell whether every
// replica runs the worker key check, and a default would list the wrong pods.
func TestTheCalloutRefusesToStartWithoutItsPodNameOrPeerSelector(t *testing.T) {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	for _, name := range []string{envPodName, envPeerSelector} {
		for _, how := range []string{"missing", "empty"} {
			t.Run(name+" "+how, func(t *testing.T) {
				setRequiredEnv(t)
				t.Setenv("KUBERNETES_SERVICE_HOST", "")
				t.Setenv(envReservedPrincipals, "callout,gateway,bridge,seed,web,console,sys")
				t.Setenv(envReservedAddressees, "platform")
				t.Setenv(name, "")
				if how == "missing" {
					if err := os.Unsetenv(name); err != nil {
						t.Fatalf("Unsetenv: %v", err)
					}
				}
				err := run(log)
				// The whole name: a refusal that names POD_NAMESPACE is not
				// one that names POD_NAME.
				if err == nil || !regexp.MustCompile(`\b`+regexp.QuoteMeta(name)+`\b`).MatchString(err.Error()) {
					t.Fatalf("run() = %v, want a refusal naming %s", err, name)
				}
			})
		}
	}
}

// The worker key check's client runs under its own limit. run() builds it
// from a copy of the REST config, so setting its limit leaves the config of
// the token reviews as it was.
func TestTheWorkerKeyClientHasItsOwnRateLimit(t *testing.T) {
	base := &rest.Config{}
	keys := withWorkerKeyLimits(rest.CopyConfig(base))
	if base.QPS != 0 || base.Burst != 0 {
		t.Fatalf("the worker key client's limit changed the config it was copied from: %v QPS / %d burst", base.QPS, base.Burst)
	}
	if keys.QPS != 50 || keys.Burst != 100 {
		t.Fatalf("worker key client limits = %v QPS / %d burst, want 50 / 100", keys.QPS, keys.Burst)
	}
}

// The TokenReview client runs under the raised rate limit, not client-go's
// 5 QPS / 10 burst defaults: at those a replica deciding sixteen connections
// at once is throttled by its own client before the API server is asked.
func TestTheTokenReviewClientRunsUnderTheRaisedRateLimit(t *testing.T) {
	cfg := withTokenReviewLimits(&rest.Config{})
	if cfg.QPS != 50 || cfg.Burst != 100 {
		t.Fatalf("TokenReview client limits = %v QPS / %d burst, want 50 / 100", cfg.QPS, cfg.Burst)
	}
}
