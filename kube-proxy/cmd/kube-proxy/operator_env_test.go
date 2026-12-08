package main

import (
	"context"
	"encoding/json"
	"log/slog"
	"os"
	"testing"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/proxyserver"
	"github.com/gke-labs/kube-agents/kube-proxy/taskgate"
)

const (
	// operatorGateEnvFixture is the environments the operator renders for kube-proxy,
	// which the operator's own tests hold its renderer and its withhold guard to
	// (k8s-operator/internal/controller/kube_proxy_profiles_test.go).
	operatorGateEnvFixture = "../../testdata/operator_gate_env.json"

	// The two outcomes a fixture case names: the binary starts on the environment, or
	// the operator withholds the gate because the binary would not.
	operatorEnvStarts   = "starts"
	operatorEnvWithheld = "withheld"

	// operatorEnvUnusedURL stands in for the upstream and the API server, which
	// building the handler does not dial.
	operatorEnvUnusedURL = "http://127.0.0.1:18080"
)

// operatorEnvFixture is the fixture's shape, as far as this test reads it.
type operatorEnvFixture struct {
	Cases []struct {
		Name    string            `json:"name"`
		Outcome string            `json:"outcome"`
		Env     map[string]string `json:"env"`
	} `json:"cases"`
}

// Every environment the operator renders for kube-proxy starts the binary, and every one
// the operator withholds is one the binary refuses: through options and the server's own
// startup checks (proxyserver.NewHandler), on the process environment, as main runs them.
// The operator's guard is a copy of these startup rules in another module, and this
// fixture holds the copy and the rules together for the cases it lists, no further: a
// startup rule added here that refuses a listed "starts" environment fails this test, and
// so does a listed "withheld" environment the binary starts on. A rule or a guard branch
// no case exercises is not checked, so each new one needs a case in the fixture.
func TestTheBinaryStartsOnExactlyWhatTheOperatorRenders(t *testing.T) {
	raw, err := os.ReadFile(operatorGateEnvFixture)
	if err != nil {
		t.Fatal(err)
	}
	var fixture operatorEnvFixture
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatalf("%s: %v", operatorGateEnvFixture, err)
	}
	// Every variable any case sets is set in every case, blank where the case leaves it
	// out, so no case inherits another's or the test process's.
	variables := map[string]bool{testAuthModeEnv: true}
	seen := map[string]int{}
	for _, c := range fixture.Cases {
		seen[c.Outcome]++
		for name := range c.Env {
			variables[name] = true
		}
	}
	if seen[operatorEnvStarts] == 0 || seen[operatorEnvWithheld] == 0 {
		t.Fatalf("the fixture holds %v; want cases of both outcomes", seen)
	}
	args := []string{
		"--upstream-url=" + operatorEnvUnusedURL,
		"--kube-api-server=" + operatorEnvUnusedURL,
		"--kube-ca-file=",
		"--kube-token-file=",
		"--listen-addr=127.0.0.1:18443",
	}
	logger := slog.New(slog.DiscardHandler)
	for _, c := range fixture.Cases {
		t.Run(c.Name, func(t *testing.T) {
			for name := range variables {
				t.Setenv(name, c.Env[name])
			}
			opts, _, err := options(nil, os.Getenv, logger)
			if err == nil {
				_, err = proxyserver.NewHandler(context.Background(), testFlagSet(), args, opts)
			}
			switch c.Outcome {
			case operatorEnvStarts:
				if err != nil {
					t.Fatalf("the binary refuses an environment the operator renders: %v", err)
				}
				// A rendered identity map turns the gate on, and with it the profile
				// audience for the map's workers.
				gated := c.Env[taskgate.IdentitiesEnv] != ""
				if (opts.Authorize != nil) != gated || (len(opts.AudienceCallers) > 0) != gated {
					t.Errorf("gate on = %v, profile audience admitted = %v; want both %v", opts.Authorize != nil, len(opts.AudienceCallers) > 0, gated)
				}
			case operatorEnvWithheld:
				if err == nil {
					t.Fatal("the binary starts on an environment the operator withholds; the operator's guard is stricter than the startup rules")
				}
			default:
				t.Fatalf("outcome %q is neither %q nor %q", c.Outcome, operatorEnvStarts, operatorEnvWithheld)
			}
		})
	}
}
