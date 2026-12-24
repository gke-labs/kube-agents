/*
Copyright 2026 Google LLC.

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
	"context"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	apiextensionsclient "k8s.io/apiextensions-apiserver/pkg/client/clientset/clientset"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/discovery"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// chartYAMLRelativePath points at the canonical Helm chart metadata so
	// TestOldestEnvtestVersionMatchesChartKubeVersionFloor holds the Makefile's
	// oldest envtest version to the chart's declared Kubernetes floor.
	chartYAMLRelativePath = "../../../charts/kube-agents/Chart.yaml"
	// operatorMakefileRelativePath is k8s-operator/Makefile relative to this package.
	operatorMakefileRelativePath = "../../Makefile"
	// oldestEnvtestMakeVar is the Makefile variable pinning the oldest supported
	// Kubernetes version for CRD compatibility tests.
	oldestEnvtestMakeVar = "ENVTEST_OLDEST_K8S_VERSION ?="
	// expectedEnvtestMinorEnvVar, when set by `make test-crds-oldest-k8s`,
	// asserts that the running envtest kube-apiserver matches that major.minor
	// version so the check cannot silently run against a newer binary.
	expectedEnvtestMinorEnvVar = "EXPECTED_ENVTEST_K8S_MINOR"
	// kubeVersionFloorPrefix is the SemVer floor prefix in Chart.yaml's kubeVersion.
	kubeVersionFloorPrefix = ">="
	// crdYAMLGlob selects every generated CRD manifest in envtestCRDDir.
	crdYAMLGlob = "*.yaml"
	// crdExpectedMinCount guards against a moved or empty CRD directory.
	crdExpectedMinCount = 8
	// crdEstablishPollInterval and crdEstablishTimeout bound waiting for each
	// admitted CRD to reach Established=True.
	crdEstablishPollInterval = 100 * time.Millisecond
	crdEstablishTimeout      = 30 * time.Second
	// crdEnvtestControlPlaneTimeout gives kube-apiserver and etcd headroom to
	// start and stop on a busy CI runner without tripping envtest's 20s default.
	crdEnvtestControlPlaneTimeout = 60 * time.Second
	// crdAdmissionTestNamespace is the namespace used for CEL admission probes.
	crdAdmissionTestNamespace = "crd-admission-check"
	// crdAlertExcludeRuleRefusal is the expected error fragment when an
	// alertExclude entry sets no effective selector.
	crdAlertExcludeRuleRefusal = "sets at least one of cluster, namespace, reason, kind or name"
)

func majorMinor(ver string) (string, error) {
	trimmed := strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(ver), kubeVersionFloorPrefix))
	trimmed = strings.TrimPrefix(trimmed, "v")
	parts := strings.Split(trimmed, ".")
	if len(parts) < 2 || parts[0] == "" || parts[1] == "" {
		return "", fmt.Errorf("cannot parse major.minor from %q", ver)
	}
	return parts[0] + "." + parts[1], nil
}

// TestOldestEnvtestVersionMatchesChartKubeVersionFloor ensures that
// ENVTEST_OLDEST_K8S_VERSION in k8s-operator/Makefile stays aligned with
// charts/kube-agents/Chart.yaml's kubeVersion floor, so raising or lowering
// the supported Kubernetes version moves the CRD compatibility check with it.
func TestOldestEnvtestVersionMatchesChartKubeVersionFloor(t *testing.T) {
	chartRaw, err := os.ReadFile(chartYAMLRelativePath)
	if err != nil {
		t.Fatalf("reading %s: %v", chartYAMLRelativePath, err)
	}
	var chart struct {
		KubeVersion string `json:"kubeVersion"`
	}
	if err := yaml.Unmarshal(chartRaw, &chart); err != nil {
		t.Fatalf("parsing %s: %v", chartYAMLRelativePath, err)
	}
	if chart.KubeVersion == "" {
		t.Fatalf("%s declares no kubeVersion", chartYAMLRelativePath)
	}
	chartMinor, err := majorMinor(chart.KubeVersion)
	if err != nil {
		t.Fatalf("parsing Chart.yaml kubeVersion: %v", err)
	}

	makeRaw, err := os.ReadFile(operatorMakefileRelativePath)
	if err != nil {
		t.Fatalf("reading %s: %v", operatorMakefileRelativePath, err)
	}
	var makeVersion string
	for _, line := range strings.Split(string(makeRaw), "\n") {
		trimmed := strings.TrimSpace(line)
		if strings.HasPrefix(trimmed, oldestEnvtestMakeVar) {
			makeVersion = strings.TrimSpace(strings.TrimPrefix(trimmed, oldestEnvtestMakeVar))
			break
		}
	}
	if makeVersion == "" {
		t.Fatalf("%s does not declare %s", operatorMakefileRelativePath, oldestEnvtestMakeVar)
	}
	makeMinor, err := majorMinor(makeVersion)
	if err != nil {
		t.Fatalf("parsing %s: %v", oldestEnvtestMakeVar, err)
	}

	if makeMinor != chartMinor {
		t.Fatalf("Makefile %s %s (minor %s) disagrees with Chart.yaml kubeVersion %q (minor %s)",
			oldestEnvtestMakeVar, makeVersion, makeMinor, chart.KubeVersion, chartMinor)
	}
}

func waitCRDEstablished(ctx context.Context, apiext apiextensionsclient.Interface, name string) error {
	deadline := time.Now().Add(crdEstablishTimeout)
	for {
		crd, err := apiext.ApiextensionsV1().CustomResourceDefinitions().Get(ctx, name, metav1.GetOptions{})
		if err != nil {
			return fmt.Errorf("getting CRD %s: %w", name, err)
		}
		for _, cond := range crd.Status.Conditions {
			if cond.Type == apiextensionsv1.Established && cond.Status == apiextensionsv1.ConditionTrue {
				return nil
			}
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("CRD %s did not reach Established=True within %s", name, crdEstablishTimeout)
		}
		time.Sleep(crdEstablishPollInterval)
	}
}

// TestAllCRDsAdmittedByAPIServerEnvtest sends every CRD manifest in
// k8s-operator/config/crd/bases/ individually to a live kube-apiserver, waits
// for each to become Established, and verifies the CEL rules that have varied
// across Kubernetes minor versions (escaped __namespace__ on alertExclude and
// optionalOldSelf on AgentProfile). `make -C k8s-operator test-crds-oldest-k8s`
// runs this against ENVTEST_OLDEST_K8S_VERSION with EXPECTED_ENVTEST_K8S_MINOR
// set so any CRD incompatibility on the oldest supported version fails CI.
func TestAllCRDsAdmittedByAPIServerEnvtest(t *testing.T) {
	if os.Getenv(envtestAssetsEnvVar) == "" {
		t.Skipf("%s is unset: run through `make -C k8s-operator test` or `make -C k8s-operator test-crds-oldest-k8s`", envtestAssetsEnvVar)
	}

	env := &envtest.Environment{
		ControlPlaneStartTimeout: crdEnvtestControlPlaneTimeout,
		ControlPlaneStopTimeout:  crdEnvtestControlPlaneTimeout,
	}
	cfg, err := env.Start()
	if err != nil {
		t.Fatalf("starting bare envtest API server: %v", err)
	}
	t.Cleanup(func() {
		if stopErr := env.Stop(); stopErr != nil {
			t.Errorf("stopping envtest API server: %v", stopErr)
		}
	})

	disc, err := discovery.NewDiscoveryClientForConfig(cfg)
	if err != nil {
		t.Fatalf("creating discovery client: %v", err)
	}
	serverVer, err := disc.ServerVersion()
	if err != nil {
		t.Fatalf("reading server version: %v", err)
	}
	gotMinor := serverVer.Major + "." + strings.TrimRight(serverVer.Minor, "+")
	t.Logf("kube-apiserver version: %s (minor %s)", serverVer.GitVersion, gotMinor)
	if wantMinor := os.Getenv(expectedEnvtestMinorEnvVar); wantMinor != "" && gotMinor != wantMinor {
		t.Fatalf("%s=%q, but envtest kube-apiserver reported minor %q (%s)",
			expectedEnvtestMinorEnvVar, wantMinor, gotMinor, serverVer.GitVersion)
	}

	files, err := filepath.Glob(filepath.Join(envtestCRDDir, crdYAMLGlob))
	if err != nil {
		t.Fatalf("globbing CRDs in %s: %v", envtestCRDDir, err)
	}
	sort.Strings(files)
	if len(files) < crdExpectedMinCount {
		t.Fatalf("found %d CRD files in %s; want at least %d", len(files), envtestCRDDir, crdExpectedMinCount)
	}

	apiext, err := apiextensionsclient.NewForConfig(cfg)
	if err != nil {
		t.Fatalf("creating apiextensions client: %v", err)
	}

	ctx := context.Background()
	for _, path := range files {
		base := filepath.Base(path)
		raw, readErr := os.ReadFile(path)
		if readErr != nil {
			t.Errorf("reading %s: %v", base, readErr)
			continue
		}
		var crd apiextensionsv1.CustomResourceDefinition
		if unmarshalErr := yaml.Unmarshal(raw, &crd); unmarshalErr != nil {
			t.Errorf("decoding %s: %v", base, unmarshalErr)
			continue
		}
		created, createErr := apiext.ApiextensionsV1().CustomResourceDefinitions().Create(ctx, &crd, metav1.CreateOptions{})
		if createErr != nil {
			t.Errorf("API server %s refused CRD %s (%s): %v", serverVer.GitVersion, base, crd.Name, createErr)
			continue
		}
		if estErr := waitCRDEstablished(ctx, apiext, created.Name); estErr != nil {
			t.Errorf("CRD %s (%s): %v", base, created.Name, estErr)
		}
	}
	if t.Failed() {
		return
	}

	cl, err := client.New(cfg, client.Options{Scheme: setupScheme()})
	if err != nil {
		t.Fatalf("creating controller-runtime client: %v", err)
	}
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: crdAdmissionTestNamespace}}); err != nil {
		t.Fatalf("creating namespace %s: %v", crdAdmissionTestNamespace, err)
	}

	// Verify PlatformAgent alertExclude CEL rule evaluates __namespace__ correctly.
	validAgent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "alert-exclude-namespace", Namespace: crdAdmissionTestNamespace},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   envtestHarnessProject,
				Location:    envtestHarnessLocation,
				ClusterName: envtestHarnessCluster,
				EventWatcher: &agentv1alpha1.EventWatcherSpec{
					AlertExclude: []agentv1alpha1.EventWatcherAlertExcludeRule{{Namespace: "payments"}},
				},
			},
		},
	}
	if err := cl.Create(ctx, validAgent); err != nil {
		t.Errorf("PlatformAgent with alertExclude.namespace refused on %s: %v", serverVer.GitVersion, err)
	}

	emptyRuleAgent := validAgent.DeepCopy()
	emptyRuleAgent.Name = "alert-exclude-empty"
	emptyRuleAgent.ResourceVersion = ""
	emptyRuleAgent.Spec.Harness.EventWatcher.AlertExclude = []agentv1alpha1.EventWatcherAlertExcludeRule{{}}
	if err := cl.Create(ctx, emptyRuleAgent); err == nil || !strings.Contains(err.Error(), crdAlertExcludeRuleRefusal) {
		t.Errorf("PlatformAgent with empty alertExclude rule on %s: want refusal containing %q, got %v",
			serverVer.GitVersion, crdAlertExcludeRuleRefusal, err)
	}

	// Verify AgentProfile optionalOldSelf CEL rules enforce create and permit update.
	sessionProfile := testAgentProfile(crdAdmissionTestNamespace, agentv1alpha1.DefaultRouteSession)
	sessionProfile.ResourceVersion, sessionProfile.Generation, sessionProfile.UID = "", 0, ""
	if err := cl.Create(ctx, &sessionProfile); err == nil || !strings.Contains(err.Error(), sessionNameRuleMessage) {
		t.Errorf("AgentProfile named %q on %s: want refusal containing %q, got %v",
			agentv1alpha1.DefaultRouteSession, serverVer.GitVersion, sessionNameRuleMessage, err)
	}

	okProfile := testAgentProfile(crdAdmissionTestNamespace, "oldest-k8s-ok")
	okProfile.ResourceVersion, okProfile.Generation, okProfile.UID = "", 0, ""
	if err := cl.Create(ctx, &okProfile); err != nil {
		t.Fatalf("creating valid AgentProfile on %s: %v", serverVer.GitVersion, err)
	}
	okProfile.Spec.Description = "updated on oldest supported kubernetes"
	if err := cl.Update(ctx, &okProfile); err != nil {
		t.Errorf("updating valid AgentProfile on %s: %v", serverVer.GitVersion, err)
	}
}
