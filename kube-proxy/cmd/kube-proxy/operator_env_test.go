package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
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

	// operatorEnvUnusedURL stands in for the upstream, which the test does not
	// dial. Each case serves its own API server (operatorEnvWorkers).
	operatorEnvUnusedURL = "http://127.0.0.1:18080"
)

// operatorEnvFixture is the fixture's shape, as far as this test reads it.
type operatorEnvFixture struct {
	Cases []struct {
		Name    string            `json:"name"`
		Outcome string            `json:"outcome"`
		Env     map[string]string `json:"env"`
		// IdentitiesFile is the Secret's identity map, which the environment names by
		// path; "" when the case renders no gate.
		IdentitiesFile string `json:"identitiesFile"`
	} `json:"cases"`
}

// Every environment and identity map the operator renders for kube-proxy starts the
// binary and admits exactly the map's workers, and every one the operator withholds is one
// the binary would not run as written: it refuses to start, doesn't load the map, or
// refuses one of its workers at authentication. Through options and the server's own
// startup checks (proxyserver.NewHandler), on the process environment, as main runs them,
// with the map written where the environment says. The operator's guard is a copy of these
// rules in another module, and this fixture holds the copy and the rules together for the
// cases it lists, no further: a rule added here that refuses a listed "starts" case fails
// this test, and so does a listed "withheld" case the binary runs as written. A rule or a
// guard branch no case exercises is not checked, so each new one needs a case in the
// fixture.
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
			gated := c.Env[taskgate.IdentitiesFileEnv] != ""
			if gated {
				// The operator mounts the Secret at a path of its own; the test writes
				// the case's map at one of the test's and points the variable there.
				path := filepath.Join(t.TempDir(), "identities.json")
				if err := os.WriteFile(path, []byte(c.IdentitiesFile), 0o600); err != nil {
					t.Fatal(err)
				}
				t.Setenv(taskgate.IdentitiesFileEnv, path)
			}
			workers, tokens, api := operatorEnvWorkers(t, c.IdentitiesFile, c.Env[taskgate.ProfileAudienceEnv])
			caseArgs := append(slices.Clone(args), "--kube-api-server="+api.URL)
			opts, _, err := options(nil, os.Getenv, logger)
			var h http.Handler
			if err == nil {
				h, err = proxyserver.NewHandler(context.Background(), testFlagSet(), caseArgs, opts)
			}
			var admitted []string
			if err == nil {
				admitted = admittedWorkers(h, workers, tokens)
			}
			switch c.Outcome {
			case operatorEnvStarts:
				if err != nil {
					t.Fatalf("the binary refuses an environment the operator renders: %v", err)
				}
				// A rendered identity map turns the gate on, and with it the profile
				// audience for exactly the map's workers.
				if (opts.Authorize != nil) != gated || (len(opts.ReloadableAudienceCallers) > 0) != gated {
					t.Errorf("gate on = %v, profile audience = %v; want both %v", opts.Authorize != nil, len(opts.ReloadableAudienceCallers) > 0, gated)
				}
				if !slices.Equal(workers, admitted) {
					t.Errorf("the binary admits %v of the map's workers %v; want all of them", admitted, workers)
				}
			case operatorEnvWithheld:
				if err == nil && slices.Equal(workers, admitted) {
					t.Fatal("the binary runs a map the operator withholds as written; the operator's guard is stricter than the binary's rules")
				}
			default:
				t.Fatalf("outcome %q is neither %q nor %q", c.Outcome, operatorEnvStarts, operatorEnvWithheld)
			}
		})
	}
}

// operatorEnvWorkers returns the map's workers, sorted, a token for each, and an API
// server that reviews each token as that worker's for the profile audience; no workers
// when the case renders no map.
func operatorEnvWorkers(t *testing.T, identitiesFile, audience string) (workers []string, tokens map[string]string, api *httptest.Server) {
	t.Helper()
	tokens = map[string]string{}
	callers := map[string]testCaller{}
	if identitiesFile != "" {
		var doc map[string]json.RawMessage
		if err := json.Unmarshal([]byte(identitiesFile), &doc); err != nil {
			t.Fatalf("identitiesFile: %v", err)
		}
		for worker := range doc {
			workers = append(workers, worker)
		}
		slices.Sort(workers)
		for i, worker := range workers {
			token := fmt.Sprintf("worker-%d-token", i)
			tokens[worker] = token
			namespace := strings.Split(worker, ":")[2]
			callers[token] = testCaller{worker, audience, namespace, fmt.Sprintf("worker-%d", i), fmt.Sprintf("worker-%d-uid", i)}
		}
	}
	return workers, tokens, newTestAPIServer(t, callers)
}

// admittedWorkers returns the workers the binary's handler admits for the profile
// audience: those whose token gets a request past authentication (no 401). Past it the
// gate refuses the request, which carries no task credential, so nothing is forwarded.
// A worker that is also a caller of another audience is refused at authentication by
// tokenreview, on every request.
func admittedWorkers(h http.Handler, workers []string, tokens map[string]string) []string {
	var admitted []string
	for _, worker := range workers {
		req := httptest.NewRequest(http.MethodGet, "/clusters/"+testClusterID+testPodsPath, nil)
		req.Header.Set("Authorization", "Bearer "+tokens[worker])
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusUnauthorized {
			admitted = append(admitted, worker)
		}
	}
	return admitted
}
