/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strings"
	"testing"
)

// How much the pinned-bases ConfigMap holds, read from the functions that
// render and measure it.

// At the size of a usual entry a ConfigMap holds five times the 2,000
// repositories the list is to take.
func TestTenThousandPinnedBasesFitTheConfigMap(t *testing.T) {
	agent := baseBranchAgent(manyPinnedRepositories(10000, 20, "release"))
	document := pinnedBasesJSON(agent)
	var pins []map[string]string
	if err := json.Unmarshal([]byte(document), &pins); err != nil || len(pins) != 10000 {
		t.Fatalf("the document holds %d entries (err %v), want 10000", len(pins), err)
	}
	if size := len(testPinnedBasesKey) + len(document); size > testConfigMapLimit {
		t.Errorf("the ConfigMap's data is %d bytes, past the limit of %d", size, testConfigMapLimit)
	}
	if msg := pinnedBasesOverLimit(agent, document); msg != "" {
		t.Errorf("10,000 pinned bases are refused: %s", msg)
	}
	if got := buildPinnedBasesConfigMap(agent, document).Data[testPinnedBasesKey]; got != document {
		t.Errorf("the ConfigMap holds %d bytes, want the document's %d", len(got), len(document))
	}
}

// The limit is the API server's: a ConfigMap's keys and values together.
func TestThePinnedBasesLimitIsTheConfigMapLimit(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration("release"))
	atLimit := strings.Repeat("x", testConfigMapLimit-len(testPinnedBasesKey))
	if msg := pinnedBasesOverLimit(agent, atLimit); msg != "" {
		t.Errorf("a document that fills the ConfigMap exactly is refused: %s", msg)
	}
	if msg := pinnedBasesOverLimit(agent, atLimit+"x"); msg == "" {
		t.Errorf("a document one byte past the ConfigMap limit is accepted")
	}
}

// No list of 2,000 accepted repositories is past the ConfigMap limit,
// whatever its names.
func TestTwoThousandOfTheLongestPinnedBasesFitTheConfigMap(t *testing.T) {
	agent := baseBranchAgent(longestNamedPinnedRepositories(2000))
	document := pinnedBasesJSON(agent)
	if want := 2000*486 + 1; len(document) != want {
		t.Fatalf("the document is %d bytes, want %d: 2,000 entries of the longest accepted names", len(document), want)
	}
	// One character more in the URL and the repository is not accepted, so
	// 486 bytes is the largest entry.
	if longer := pinnedBasesJSON(baseBranchAgent(manyPinnedRepositories(3, 213, "release"))); longer != "" {
		t.Fatalf("a 257-character URL was accepted: %d bytes", len(longer))
	}
	if msg := pinnedBasesOverLimit(agent, document); msg != "" {
		t.Errorf("2,000 pinned bases are refused: %s", msg)
	}
}

// The variable carries the document up to 64 KiB, and one byte past that the
// sentence a broker from before the file refuses to start on.
func TestThePinnedBasesVariableSwitchesAtSixtyFourKibibytes(t *testing.T) {
	atEdge := strings.Repeat("x", 64<<10)
	for name, tc := range map[string]struct {
		document string
		copied   bool
	}{
		"one byte under": {atEdge[1:], true},
		"at the edge":    {atEdge, true},
		"one byte over":  {atEdge + "x", false},
	} {
		env := credentialProxyBaseEnv(tc.document)
		if value, count := envValueCount(env, testPinnedBasesFileEnv); count != 1 || value != testPinnedBasesPath {
			t.Errorf("%s: %s = %q (%d times), want %q once", name, testPinnedBasesFileEnv, value, count, testPinnedBasesPath)
		}
		// The digest is of the document, which is what the file holds, on
		// either side of the switch: never of the sentence in the variable.
		sum := sha256.Sum256([]byte(tc.document))
		if digest, count := envValueCount(env, testPinnedBasesDigestEnv); count != 1 || digest != hex.EncodeToString(sum[:]) {
			t.Errorf("%s: %s = %q (%d times), want the SHA-256 of the document once", name, testPinnedBasesDigestEnv, digest, count)
		}
		value, count := envValueCount(env, testPinnedBasesEnv)
		if count != 1 {
			t.Fatalf("%s: %s is rendered %d times, want once", name, testPinnedBasesEnv, count)
		}
		if tc.copied && value != tc.document {
			t.Errorf("%s: %s holds %d bytes, want the document's %d", name, testPinnedBasesEnv, len(value), len(tc.document))
		}
		if !tc.copied && (json.Valid([]byte(value)) || len(value) > 1024 || !strings.Contains(value, testPinnedBasesFileEnv)) {
			t.Errorf("%s: %s = %d bytes %.80q, want the short sentence that is not JSON and names %s", name, testPinnedBasesEnv, len(value), value, testPinnedBasesFileEnv)
		}
	}
	if env := credentialProxyBaseEnv(""); len(env) != 0 {
		t.Errorf("with no base pinned the broker gets %v, want no variable", env)
	}
}

// The builder lists the accepted repositories for the document once: its env
// and its mount read the one rendering, so a caller that hands it one (the
// reconcile, for the ConfigMap) is the only reader of the spec.
func TestTheBrokerDeploymentRendersTheGivenPinnedBases(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration("release"))
	given := `[{"repository":"https://github.com/gke-labs/given","branch":"given"}]`
	dep := buildCredentialProxyDeploymentForPlugins(agent, "policy", nil, allBrokerCallersOwned, credentialProxyProfileConfig{PinnedBases: &given}, false)
	if value, _ := envValueCount(brokerContainerOf(t, dep).Env, testPinnedBasesEnv); value != given {
		t.Errorf("%s = %q, want the given document", testPinnedBasesEnv, value)
	}
	own := buildCredentialProxyDeployment(agent, "policy")
	if dep.Spec.Template.Annotations[testPinnedBasesHash] == own.Spec.Template.Annotations[testPinnedBasesHash] {
		t.Errorf("the hash annotation is the spec's document's, not the given one's")
	}
	none := ""
	assertNoPinnedBasesFile(t, buildCredentialProxyDeploymentForPlugins(agent, "policy", nil, allBrokerCallersOwned, credentialProxyProfileConfig{PinnedBases: &none}, false))
}
