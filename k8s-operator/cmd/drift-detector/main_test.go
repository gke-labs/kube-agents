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
	"context"
	"errors"
	"flag"
	"path/filepath"
	"runtime/debug"
	"strings"
	"testing"
	"time"

	container "google.golang.org/api/container/v1"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
)

func TestParseFlagsDefaults(t *testing.T) {
	f, err := parseFlags([]string{"--project", "example-project"})
	if err != nil {
		t.Fatalf("parseFlags returned error: %v", err)
	}
	if f.project != "example-project" {
		t.Errorf("project = %q, want example-project", f.project)
	}
	if f.subscription != defaultSubscriptionName {
		t.Errorf("subscription = %q, want %q", f.subscription, defaultSubscriptionName)
	}
	if f.maxMessages != defaultMaxMessages {
		t.Errorf("maxMessages = %d, want %d", f.maxMessages, defaultMaxMessages)
	}
}

// The classifier flags default to the permissive end: no allowlist, and any
// domain counts as human. A default that silently narrowed the human test
// would drop real drift with nothing in the log to say so.
func TestParseFlagsClassifierDefaults(t *testing.T) {
	f, err := parseFlags([]string{"--project", "example-project"})
	if err != nil {
		t.Fatalf("parseFlags returned error: %v", err)
	}
	if f.automationPrincipals != "" {
		t.Errorf("automationPrincipals = %q, want empty", f.automationPrincipals)
	}
	if f.humanDomains != "" {
		t.Errorf("humanDomains = %q, want empty", f.humanDomains)
	}
	if f.logDropped {
		t.Error("logDropped = true, want false: a line per drop is the whole audit stream")
	}
}

func TestParseFlagsClassifierValues(t *testing.T) {
	f, err := parseFlags([]string{
		"--project", "example-project",
		"--automation-principals", "ci-bot@example.com,kubelet-nodepool-bootstrap",
		"--human-domains", "corp.example",
		"--log-dropped",
	})
	if err != nil {
		t.Fatalf("parseFlags returned error: %v", err)
	}
	if want := "ci-bot@example.com,kubelet-nodepool-bootstrap"; f.automationPrincipals != want {
		t.Errorf("automationPrincipals = %q, want %q", f.automationPrincipals, want)
	}
	if f.humanDomains != "corp.example" {
		t.Errorf("humanDomains = %q, want corp.example", f.humanDomains)
	}
	if !f.logDropped {
		t.Error("logDropped = false, want true")
	}
}

// The two classifier flags are both strings, so transposing them at the
// NewClassifier call site compiles and vets clean, and every test that builds a
// Classifier directly still passes while the deployed detector classifies the
// whole stream wrongly. This drives the wiring from parsed flags instead, which
// is the only place that mistake is visible.
func TestNewFilterFromFlagsWiring(t *testing.T) {
	f, err := parseFlags([]string{
		"--project", "example-project",
		"--automation-principals", "ci-bot@example.com",
		"--human-domains", "corp.example",
		"--log-dropped",
	})
	if err != nil {
		t.Fatalf("parseFlags returned error: %v", err)
	}
	// nil getter: this test is about the flags reaching the classifier, and a
	// nil getter keeps the join from being the thing under test.
	filter, _ := newFilterFromFlags(f, nil, logDriftEvent, nil, digestRoutes{})

	if !filter.logDropped {
		t.Error("logDropped did not reach the filter")
	}

	for _, principal := range []string{
		"ci-bot@example.com", // the allowlist: automation
		"ada@corp.example",   // the configured domain: human, and actionable
		"mallory@other.test", // a domain, but not a configured one
	} {
		filter.Handle(context.Background(), AuditRecord{Principal: principal, StatusCode: statusCodeOK})
	}

	counts := filter.Counts()
	if got := counts.ByTier[TierAutomation]; got != 1 {
		t.Errorf("automation = %d, want 1 -- the allowlist did not reach the classifier", got)
	}
	if got := counts.ByTier[TierHuman]; got != 1 {
		t.Errorf("human = %d, want 1 -- the domain list did not reach the classifier", got)
	}
	if got := counts.ByTier[TierUnattributed]; got != 1 {
		t.Errorf("unattributed = %d, want 1", got)
	}
	if counts.Actionable != 1 {
		t.Errorf("actionable = %d, want 1", counts.Actionable)
	}
}

// The direct cluster identity is assembled from three flag values, one of which
// (--project) is not named after the field it fills, so a transposition or an
// omission here is invisible to the compiler and to go vet -- the same hazard
// NewClassifier has and the reason newFilterFromFlags exists at all. The result
// would be a detector that matches no record and reports the whole stream
// unreachable, and no test constructing a joiner directly would see it.
func TestNewFilterFromFlagsWiresTheJoin(t *testing.T) {
	f, err := parseFlags([]string{
		"--project", "example-project",
		"--cluster-name", "prod-a",
		"--cluster-location", "us-central1",
		"--gitops-managers", "argocd-controller",
		"--in-cluster",
	})
	if err != nil {
		t.Fatalf("parseFlags returned error: %v", err)
	}

	// The project half comes from --project rather than a flag of its own, so
	// this also pins that wiring: a set keyed on an empty project matches
	// nothing, and every record would come out unreachable.
	want := clusterIdentity{Project: "example-project", Location: "us-central1", Cluster: "prod-a"}
	if got := directClusterIdentity(f); got != want {
		t.Errorf("directClusterIdentity = %+v, want %+v", got, want)
	}

	// Assembled as realMain assembles it, so the test covers the path the binary
	// takes rather than a shortcut around buildClusterSet.
	stub := &stubGetter{obj: managedFieldsObject()}
	clusters := buildClusterSet(stub, directClusterIdentity(f), nil)
	filter, join := newFilterFromFlags(f, clusters, logDriftEvent, nil, digestRoutes{})

	if got := join.Clusters(); got != 1 {
		t.Errorf("joiner.Clusters() = %d, want 1 -- the getter did not reach the joiner", got)
	}
	if _, ok := join.clusters[want]; !ok {
		t.Errorf("joiner.clusters = %v, want the flags' identity as a key", join.clusters)
	}
	if !join.gitopsManagers["argocd-controller"] {
		t.Errorf("joiner.gitopsManagers = %v, want argocd-controller in it", join.gitopsManagers)
	}

	// End to end through the filter: a human change on this cluster has to come
	// out the other side as an enriched join, which is the only assertion that
	// covers the filter and the joiner being connected at all.
	// All three identity fields, because the gate ANDs them: a record carrying
	// only the cluster name comes out unreachable and Enriched stays zero.
	filter.Handle(context.Background(), AuditRecord{
		Principal:  "ada@example.com",
		Project:    "example-project",
		Location:   "us-central1",
		Cluster:    "prod-a",
		Verb:       "patch",
		StatusCode: statusCodeOK,
		Resource:   ResourceRef{Group: "apps", Version: "v1", Namespace: "prod", Resource: "deployments", Name: "api"},
	})

	if got := join.Counts().Enriched; got != 1 {
		t.Errorf("enriched = %d, want 1 -- the filter is not forwarding to the join", got)
	}
}

// The scope reaches the joiner through one line of newFilterFromFlags, and
// every other newJoiner call in the package passes nil for it -- which is also
// what that line would read if --profiles-dir stopped reaching it. The joiner
// tests drive the hold through a stub scope and cannot see that, so this one
// goes from parsed flags to a held record through a real profiles directory.
func TestNewFilterFromFlagsWiresTheScope(t *testing.T) {
	dir := t.TempDir()
	writeScopeProfile(t, dir, "prod-b", clusterIdentity{Project: "example-project", Location: "us-central1", Cluster: "prod-b"})
	f, err := parseFlags([]string{
		"--project", "example-project",
		"--cluster-name", "prod-a",
		"--cluster-location", "us-central1",
		"--in-cluster",
		"--profiles-dir", dir,
	})
	if err != nil {
		t.Fatalf("parseFlags returned error: %v", err)
	}
	clusters := buildClusterSet(&stubGetter{obj: managedFieldsObject()}, directClusterIdentity(f), nil)
	var got []DriftEvent
	filter, join := newFilterFromFlags(f, clusters, func(_ context.Context, e DriftEvent) { got = append(got, e) }, nil, digestRoutes{})

	if join.scope == nil {
		t.Fatal("joiner.scope = nil with --profiles-dir set -- the scope did not reach the joiner, and nothing is ever held")
	}
	if join.skipBacklog {
		t.Error("joiner.skipBacklog set when the caller passed false")
	}
	if _, j := newFilterFromFlags(f, clusters, logDriftEvent, nil, digestRoutes{backlog: true}); !j.skipBacklog {
		t.Error("joiner.skipBacklog not set when the caller passed true -- backlog records would be carded")
	}
	// The inject's seen set reaches the joiner through the same call.
	injectHandler := newDriftInjectHandler(nil)
	if _, j := newFilterFromFlags(f, clusters, injectHandler.Handle, injectHandler.AlreadyInjected, digestRoutes{}); j.injected == nil {
		t.Error("joiner.injected = nil when the inject handler's hook was passed")
	}
	// One record from the cluster the directory names and one from a cluster
	// it does not; the join reaches neither. Only the second is held.
	for _, cluster := range []string{"prod-b", "prod-c"} {
		filter.Handle(context.Background(), AuditRecord{
			Principal:  "ada@example.com",
			Project:    "example-project",
			Location:   "us-central1",
			Cluster:    cluster,
			Verb:       "patch",
			StatusCode: statusCodeOK,
			Resource:   ResourceRef{Group: "apps", Version: "v1", Namespace: "prod", Resource: "deployments", Name: "api"},
		})
	}
	if len(got) != 2 {
		t.Fatalf("forwarded %d event(s), want 2", len(got))
	}
	if got[0].OutOfScope {
		t.Error("the prod-b record was held, want forwarded: a profile in --profiles-dir names it")
	}
	if !got[1].OutOfScope {
		t.Error("the prod-c record was not held, want held: no profile in --profiles-dir names it")
	}
	if c := join.Counts(); c.Unreachable != 2 || c.OutOfScope != 1 {
		t.Errorf("counts = %+v, want unreachable=2 out_of_scope=1", c)
	}

	// And without the flag, no scope: the detector was never told one.
	f, err = parseFlags([]string{"--project", "example-project", "--cluster-name", "prod-a", "--cluster-location", "us-central1", "--in-cluster"})
	if err != nil {
		t.Fatalf("parseFlags returned error: %v", err)
	}
	if _, join := newFilterFromFlags(f, clusters, logDriftEvent, nil, digestRoutes{}); join.scope != nil {
		t.Errorf("joiner.scope = %#v without --profiles-dir, want nil", join.scope)
	}
}

// realMain rejects bad configuration before it builds a client, so these cases
// need no credentials and no subscription.
func TestRealMainRejectsBadConfiguration(t *testing.T) {
	tests := []struct {
		name    string
		argv    []string
		wantErr string
	}{
		{
			name:    "project is required",
			argv:    []string{},
			wantErr: "--project is required",
		},
		{
			name:    "subscription must not be empty",
			argv:    []string{"--project", "p", "--subscription", ""},
			wantErr: "--subscription must not be empty",
		},
		{
			name:    "max-messages below one",
			argv:    []string{"--project", "p", "--max-messages", "0"},
			wantErr: "--max-messages must be between",
		},
		{
			name:    "max-messages above the API ceiling",
			argv:    []string{"--project", "p", "--max-messages", "1001"},
			wantErr: "--max-messages must be between",
		},
		{
			// Zero would expire every batch before its first lookup, so the
			// join would be off with nothing in the output saying so.
			name:    "batch-join-budget of zero",
			argv:    []string{"--project", "p", "--batch-join-budget", "0s"},
			wantErr: "--batch-join-budget must be between",
		},
		{
			// Above the ceiling the budget guarantees the redelivery it exists
			// to prevent: Pub/Sub's own maximum ack deadline is 600s.
			name:    "batch-join-budget above the ceiling",
			argv:    []string{"--project", "p", "--batch-join-budget", "10m"},
			wantErr: "--batch-join-budget must be between",
		},
		{
			name:    "in-cluster and kubeconfig both name the one cluster the join reads",
			argv:    []string{"--project", "p", "--in-cluster", "--kubeconfig", "/tmp/kubeconfig", "--cluster-name", "prod-a"},
			wantErr: "mutually exclusive",
		},
		{
			// Refused rather than defaulted: without a name the join cannot
			// tell a record from this cluster from one about a same-named
			// object elsewhere, and guessing reads the wrong object silently.
			name:    "in-cluster without a cluster name",
			argv:    []string{"--project", "p", "--in-cluster"},
			wantErr: "--cluster-name and --cluster-location are both required",
		},
		{
			name:    "kubeconfig without a cluster name",
			argv:    []string{"--project", "p", "--kubeconfig", "/tmp/kubeconfig"},
			wantErr: "--cluster-name and --cluster-location are both required",
		},
		{
			// The half-identity case, and the one the name-only check used to
			// let through: a GKE cluster name is unique within a project and
			// location, so "prod-a" with no location matches a same-named
			// cluster in every other region the subscription carries.
			name:    "cluster name without its location",
			argv:    []string{"--project", "p", "--in-cluster", "--cluster-name", "prod-a"},
			wantErr: "--cluster-name and --cluster-location are both required",
		},
		{
			name:    "cluster location without its name",
			argv:    []string{"--project", "p", "--in-cluster", "--cluster-location", "us-central1"},
			wantErr: "--cluster-name and --cluster-location are both required",
		},
		{
			// The inverse misconfiguration: a name with nothing to read
			// through would otherwise start a detector that enriches nothing.
			name:    "cluster name with no credentials to reach it",
			argv:    []string{"--project", "p", "--cluster-name", "prod-a"},
			wantErr: "without --in-cluster or --kubeconfig",
		},
		{
			name:    "cluster location with no credentials to reach it",
			argv:    []string{"--project", "p", "--cluster-location", "us-central1"},
			wantErr: "without --in-cluster or --kubeconfig",
		},
		{
			// A project number pulls the subscription perfectly well and then
			// matches no record at all, because the join compares it against
			// project_id, which is always the ID. Everything comes out
			// unreachable -- which is also what a healthy single-cluster
			// detector reports for the rest of the project, so nothing at
			// runtime tells the two apart.
			name:    "project given as a number with a direct cluster",
			argv:    []string{"--project", "123456789012", "--in-cluster", "--cluster-name", "prod-a", "--cluster-location", "us-central1"},
			wantErr: "is a project number",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			err := realMain(tc.argv)
			if err == nil {
				t.Fatalf("realMain(%v) succeeded, want error", tc.argv)
			}
			if !strings.Contains(err.Error(), tc.wantErr) {
				t.Errorf("realMain(%v) error = %q, want it to contain %q", tc.argv, err, tc.wantErr)
			}
		})
	}
}

// The refusal above is keyed on the direct credentials, not on the join being
// on: the profile fan-in reads --project for nothing but the subscription, since
// each profile carries its own project and a record is matched on the full
// triple, so a number there is a working configuration and refusing it would
// reject a local run on the fan-in alone. The table cannot hold that case,
// because its loop wants an error; TestRealMainTakesAProjectNumberOnTheFanInAlone
// drives realMain past the check instead.
func TestRefuseProjectNumber(t *testing.T) {
	cases := []struct {
		name       string
		project    string
		directJoin bool
		wantErr    bool
	}{
		{"number with a direct cluster", "123456789012", true, true},
		{"number on the profile fan-in alone", "123456789012", false, false},
		{"id with a direct cluster", "example-project", true, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := refuseProjectNumber(tc.project, tc.directJoin)
			if (err != nil) != tc.wantErr {
				t.Fatalf("refuseProjectNumber(%q, %v) = %v, want error: %v", tc.project, tc.directJoin, err, tc.wantErr)
			}
			if err != nil && !strings.Contains(err.Error(), "is a project number") {
				t.Errorf("error = %q, want it to name the project number", err)
			}
		})
	}
}

// The wiring, not the helper: realMain has to key the refusal on the direct
// credentials, and restoring the old key -- the join being on at all -- passes
// TestRefuseProjectNumber untouched. A missing --profiles-dir is the stop that
// makes this deterministic: discovery is fatal on it, and it comes after the
// refusal and before the Pub/Sub client, so the run ends on the directory
// rather than on credentials this test does not have.
func TestRealMainTakesAProjectNumberOnTheFanInAlone(t *testing.T) {
	missing := filepath.Join(t.TempDir(), "profiles")
	argv := []string{"--project", "123456789012", "--profiles-dir", missing}
	err := realMain(argv)
	if err == nil {
		t.Fatalf("realMain(%v) succeeded, want it to stop on the missing profiles directory", argv)
	}
	if strings.Contains(err.Error(), "is a project number") {
		t.Fatalf("realMain(%v) refused the project number with no direct credentials: %v", argv, err)
	}
	if !strings.Contains(err.Error(), "does not exist yet") {
		t.Errorf("realMain(%v) error = %q, want the missing-directory stop, which proves the run got past the project check", argv, err)
	}
}

func TestRealMainRefusesAClusterTheCredentialsDoNotReach(t *testing.T) {
	// The one case in this file that runs past the flag validation, and the
	// reason realMain builds the cluster side before the Pub/Sub client: every
	// other case returns before newPubsubSource, which wants credentials, so
	// nothing downstream of it was reachable from a test at all. What is pinned
	// here is the wiring rather than the comparison -- TestVerifyClusterIdentity
	// covers the comparison, and it stays green if this call site logs the
	// mismatch instead of returning it, which would leave a detector that
	// announces it is reading the wrong cluster and then reads it.
	//
	// No credentials are needed: building a client from a kubeconfig connects to
	// nothing, and the identity comes out of the file's own context name.
	const reachesUSEast4 = `apiVersion: v1
kind: Config
clusters:
  - name: prod-a
    cluster:
      server: https://127.0.0.1:1
contexts:
  - name: gke_example-project_us-east4_prod-a
    context:
      cluster: prod-a
      user: prod-a
current-context: gke_example-project_us-east4_prod-a
users:
  - name: prod-a
    user:
      token: not-a-real-token
`

	argv := []string{
		"--project", "example-project",
		"--kubeconfig", writeKubeconfig(t, reachesUSEast4),
		"--cluster-name", "prod-a",
		"--cluster-location", "us-central1",
	}

	err := realMain(argv)
	if err == nil {
		t.Fatalf("realMain(%v) succeeded, want it to refuse a cluster the credentials do not reach", argv)
	}
	if want := "refusing to enrich"; !strings.Contains(err.Error(), want) {
		t.Errorf("realMain error = %q, want it to contain %q", err, want)
	}
}

// The identity check runs before the profile scan, and the ordering is load
// bearing rather than incidental: reversed, a detector refusing to start on a
// --cluster-name typo would first mint a token and ask the GKE API about every
// cluster in the fleet. Nothing else pins it -- the two blocks are independent,
// so a reorder compiles and every other test stays green -- and this is also
// the only test that drives realMain with both credential sources configured.
func TestRealMainVerifiesTheDirectClusterBeforeScanningProfiles(t *testing.T) {
	const reachesUSEast4 = `apiVersion: v1
kind: Config
clusters:
  - name: prod-a
    cluster:
      server: https://127.0.0.1:1
contexts:
  - name: gke_example-project_us-east4_prod-a
    context:
      cluster: prod-a
      user: prod-a
current-context: gke_example-project_us-east4_prod-a
users:
  - name: prod-a
    user:
      token: not-a-real-token
`

	// stubGKE first, for its TokenSource: Discover mints the token before it
	// calls Describe and skips the profile if minting fails, so a nil
	// TokenSource would fall through to Application Default Credentials and
	// leave described at 0 on any host without them -- green with the ordering
	// reversed, which is the one thing this test exists to catch.
	stubGKE(t)
	described := 0
	profilesDiscovery.Describe = func(context.Context, clusterprofiles.Identity) (*container.Cluster, error) {
		described++
		return nil, errors.New("the scan should not have run")
	}

	profiles := t.TempDir()
	writeClusterProfile(t, profiles, "example-project-us-central1-prod-b", "example-project", "prod-b", "us-central1")

	// --cluster-location disagrees with the kubeconfig's own context, which is
	// the mismatch verifyClusterIdentity is fatal on.
	argv := []string{
		"--project", "example-project",
		"--kubeconfig", writeKubeconfig(t, reachesUSEast4),
		"--cluster-name", "prod-a",
		"--cluster-location", "us-central1",
		"--profiles-dir", profiles,
	}

	err := realMain(argv)
	if err == nil {
		t.Fatalf("realMain(%v) succeeded, want it to refuse the mismatched direct cluster", argv)
	}
	if want := "refusing to enrich"; !strings.Contains(err.Error(), want) {
		t.Errorf("realMain error = %q, want it to contain %q", err, want)
	}
	if described != 0 {
		t.Errorf("GKE describe called %d time(s) before the identity check refused; want 0", described)
	}
}

// The line an operator gets when the join came up with nothing. Two of the four
// branches reach this function looking like an empty profiles directory and are
// told apart only by the scan: every profile failed (Skipped), or the directory
// could not be opened at all (DirUnreadable). Report either as "no profiles
// yet" and the operator goes to wait on cluster-agent-reconcile when the cause
// is IAM, a mistyped --project, or a broken mount.
func TestJoinDisabledReason(t *testing.T) {
	for _, tc := range []struct {
		name        string
		profilesDir string
		scan        profileScan
		want        string
	}{
		{"no sources at all", "", profileScan{}, "no cluster credentials (--in-cluster, --kubeconfig or --profiles-dir)"},
		{"a profiles dir with nothing in it yet", "/opt/data/profiles", profileScan{}, "no Cluster Agent profiles in /opt/data/profiles yet, and no --in-cluster or --kubeconfig"},
		{"a profiles dir where every profile failed", "/opt/data/profiles", profileScan{Skipped: 5}, "all 5 Cluster Agent profile(s) in /opt/data/profiles were skipped for the reasons above, and no --in-cluster or --kubeconfig"},
		{"one profile, and it failed", "/opt/data/profiles", profileScan{Skipped: 1}, "all 1 Cluster Agent profile(s) in /opt/data/profiles were skipped for the reasons above, and no --in-cluster or --kubeconfig"},
		{"a profiles dir that could not be read", "/opt/data/profiles", profileScan{DirUnreadable: true}, "the Cluster Agent profiles in /opt/data/profiles could not be read at all (the error is above, and a restart will not clear it), and no --in-cluster or --kubeconfig"},
		// Cannot arise today -- nothing is skipped per-profile until the
		// directory has been read -- and pinned anyway, because the branch order
		// is the only thing deciding it and a reordering would otherwise be
		// silent.
		{"unreadable outranks a skip count", "/opt/data/profiles", profileScan{Skipped: 3, DirUnreadable: true}, "the Cluster Agent profiles in /opt/data/profiles could not be read at all (the error is above, and a restart will not clear it), and no --in-cluster or --kubeconfig"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := joinDisabledReason(tc.profilesDir, tc.scan); got != tc.want {
				t.Errorf("joinDisabledReason(%q, %+v) = %q, want %q", tc.profilesDir, tc.scan, got, tc.want)
			}
		})
	}
}

// The two shutdown lines that name the unreachable clusters tell the operator
// what became of their records, one line per disposition: the first names the
// clusters a profile names and the run could not join (or every unreachable
// cluster when the scope was unknown: no --profiles-dir, or a directory the
// scope could not read), whose records went out thin; the second names the
// clusters no readable profile names, whose records were held -- profile them,
// exclude them, or fix the profile the scope logged.
func TestUnreachableClustersLine(t *testing.T) {
	names := []string{`"example-project/us-central1/prod-b"=3`}
	got := unreachableClustersLine(names)
	for _, want := range []string{"forwarded without ownership", "Cluster Agent profile names them", "could not be read", names[0]} {
		if !strings.Contains(got, want) {
			t.Errorf("unreachableClustersLine() = %q, want it to contain %q", got, want)
		}
	}
	if strings.Contains(got, "outside the install's scope") {
		t.Errorf("unreachableClustersLine() = %q, want it not to claim a hold that did not happen", got)
	}
}

func TestOutOfScopeClustersLine(t *testing.T) {
	names := []string{`"example-project/us-central1/prod-b"=3`}
	got := outOfScopeClustersLine(names)
	for _, want := range []string{"outside the install's scope", "no readable Cluster Agent profile names them", "held out of the inject", "exclude them", "fix the profile", names[0]} {
		if !strings.Contains(got, want) {
			t.Errorf("outOfScopeClustersLine() = %q, want it to contain %q", got, want)
		}
	}
	if strings.Contains(got, "forwarded without ownership") {
		t.Errorf("outOfScopeClustersLine() = %q, want it not to say the records were forwarded", got)
	}
}

func TestLooksLikeProjectNumber(t *testing.T) {
	// The whole test is "nothing but digits", and it is exact rather than
	// heuristic because a GCP project ID must begin with a lowercase letter.
	// Worth pinning both directions: widened, this rejects real project IDs at
	// startup and the detector will not run at all.
	for value, want := range map[string]bool{
		"123456789012":        true,
		"1":                   true,
		"example-project":     false,
		"project-2":           false,
		"2nd-project":         false, // not a legal project ID either, but not this check's business
		"":                    false,
		"123456789012-backup": false,
	} {
		if got := looksLikeProjectNumber(value); got != want {
			t.Errorf("looksLikeProjectNumber(%q) = %v, want %v", value, got, want)
		}
	}
}

// --help must not be reported as a failure: main swallows flag.ErrHelp and
// exits zero, and that only works if parseFlags propagates it unwrapped.
func TestParseFlagsHelpIsErrHelp(t *testing.T) {
	_, err := parseFlags([]string{"--help"})
	if !errors.Is(err, flag.ErrHelp) {
		t.Errorf("parseFlags(--help) error = %v, want flag.ErrHelp", err)
	}
}

// The drift-pubsub module's subscription_id output is fully qualified and its
// README feeds it to --subscription, while the default is a bare id. Prefixing
// the qualified form would pull projects/P/subscriptions/projects/P/... which
// does not exist -- and an empty subscription reads exactly like no drift.
func TestSubscriptionPath(t *testing.T) {
	tests := []struct {
		name         string
		project      string
		subscription string
		want         string
	}{
		{
			name:         "bare id is qualified with the project",
			project:      "example-project",
			subscription: defaultSubscriptionName,
			want:         "projects/example-project/subscriptions/platform-agent-drift-audit-sub",
		},
		{
			name:         "already-qualified name passes through",
			project:      "example-project",
			subscription: "projects/other-project/subscriptions/platform-agent-drift-audit-sub",
			want:         "projects/other-project/subscriptions/platform-agent-drift-audit-sub",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := subscriptionPath(tc.project, tc.subscription); got != tc.want {
				t.Errorf("subscriptionPath(%q, %q) = %q, want %q", tc.project, tc.subscription, got, tc.want)
			}
		})
	}
}

// #1936: the first-pull deadline defaults to ten minutes, takes 0 to turn it
// off, and refuses a negative value rather than reading it as off.
func TestFirstPullDeadlineFlag(t *testing.T) {
	f, err := parseFlags([]string{"--project", "example-project"})
	if err != nil {
		t.Fatal(err)
	}
	if f.firstPullDeadline != 10*time.Minute {
		t.Errorf("default --first-pull-deadline = %s, want 10m", f.firstPullDeadline)
	}
	if f, err = parseFlags([]string{"--project", "example-project", "--first-pull-deadline", "0"}); err != nil || f.firstPullDeadline != 0 {
		t.Errorf("--first-pull-deadline 0 parsed to %v, %v; want 0 and no error", f, err)
	}
	if err := realMain([]string{"--project", "example-project", "--first-pull-deadline", "-1m"}); err == nil || !strings.Contains(err.Error(), "--first-pull-deadline") {
		t.Errorf("a negative --first-pull-deadline was not refused: %v", err)
	}
	if got := exitStatus(errors.New("anything else")); got != exitFailure {
		t.Errorf("exitStatus of an ordinary error = %d, want exitFailure (%d)", got, exitFailure)
	}
}

// applyMemoryLimit sets the runtime's soft limit to a quarter of what the
// operator reports as the container's limit (#1934), and leaves it alone when
// GOMEMLIMIT is set. internal/memlimit's tests cover the derivation; this pins
// the detector's own variable and its own share.
func TestApplyMemoryLimit_SetsTheRuntimeSoftLimit(t *testing.T) {
	// SetMemoryLimit(-1) reads the current limit without changing it.
	prev := debug.SetMemoryLimit(-1)
	t.Cleanup(func() { debug.SetMemoryLimit(prev) })

	t.Setenv("GOMEMLIMIT", "")
	t.Setenv("DRIFT_DETECTOR_MEMORY_LIMIT_BYTES", "2147483648")
	applyMemoryLimit()
	if got := debug.SetMemoryLimit(-1); got != 536870912 {
		t.Errorf("runtime soft limit = %d, want 536870912", got)
	}

	debug.SetMemoryLimit(prev)
	t.Setenv("GOMEMLIMIT", "256MiB")
	applyMemoryLimit()
	if got := debug.SetMemoryLimit(-1); got != prev {
		t.Errorf("runtime soft limit = %d with GOMEMLIMIT set, want it untouched at %d", got, prev)
	}
}

// realMain applies the limit before anything that can fail: a missing
// --project stops the run straight after it, and the runtime's limit shows
// whether the call happened.
func TestRealMain_AppliesTheMemoryLimitBeforeValidating(t *testing.T) {
	prev := debug.SetMemoryLimit(-1)
	t.Cleanup(func() { debug.SetMemoryLimit(prev) })
	t.Setenv("GOMEMLIMIT", "")
	t.Setenv("DRIFT_DETECTOR_MEMORY_LIMIT_BYTES", "2147483648")

	if err := realMain(nil); err == nil || !strings.Contains(err.Error(), "--project") {
		t.Fatalf("want realMain to stop on the missing --project, got err=%v", err)
	}
	if got := debug.SetMemoryLimit(-1); got != 536870912 {
		t.Errorf("runtime soft limit after realMain = %d, want 536870912", got)
	}
}
