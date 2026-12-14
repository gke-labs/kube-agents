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
	"encoding/json"
	"reflect"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/types"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	billingStandardTable = "finops-prod.billing.gcp_billing_export_v1_0123AB_456CDE_789F01"
	billingDetailedView  = "finops-views.agent.billing_detailed"
	billingDetailedTable = "finops-prod.billing.gcp_billing_export_resource_v1_0123AB_456CDE_789F01"
	billingInstallUID    = "5f1c6d1e-3b1a-4c55-9f0e-0c2f7b1d9a10"
)

// billingAgent is a broker-pod agent with the billing setting: the raw
// standard export, acknowledged, and a view over the detailed one.
func billingAgent() *agentv1alpha1.PlatformAgent {
	agent := brokerPodAgent()
	agent.UID = types.UID(billingInstallUID)
	if agent.Spec.Integration == nil {
		agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{}
	}
	agent.Spec.Integration.BillingExport = &agentv1alpha1.BillingExportSpec{
		JobProject:    "finops-queries",
		Location:      "EU",
		StandardTable: agentv1alpha1.BillingExportTable{Table: billingStandardTable},
		DetailedTable: &agentv1alpha1.BillingExportTable{
			Table:           billingDetailedView,
			ViewSources:     []string{billingDetailedTable},
			PartitionColumn: "export_partition_time",
		},
		MaxBytesBilledPerQuery:  "10Gi",
		MaxBytesBilledPerDay:    "200Gi",
		AcknowledgeWholeAccount: true,
	}
	return agent
}

func billingMounts(mounts []corev1.VolumeMount) []corev1.VolumeMount {
	var found []corev1.VolumeMount
	for _, mount := range mounts {
		if mount.MountPath == billingExportMountPath {
			found = append(found, mount)
		}
	}
	return found
}

// The broker reads the install's own facts, the two limits as byte counts,
// and the install's identifier, and nothing else of the setting: the
// acknowledgement is the schema's business and stays out of the file.
func TestTheBillingSettingRendersIntoThePolicyConfigMap(t *testing.T) {
	cm := buildCredentialProxyPolicyConfigMap(billingAgent())
	var got map[string]any
	if err := json.Unmarshal([]byte(cm.Data[billingExportKey]), &got); err != nil {
		t.Fatalf("%s is not JSON: %v", billingExportKey, err)
	}
	want := map[string]any{
		"installId":     billingInstallUID,
		"jobProject":    "finops-queries",
		"location":      "EU",
		"standardTable": map[string]any{"table": billingStandardTable},
		"detailedTable": map[string]any{
			"table":           billingDetailedView,
			"viewSources":     []any{billingDetailedTable},
			"partitionColumn": "export_partition_time",
		},
		"maxBytesBilledPerQuery": float64(10 << 30),
		"maxBytesBilledPerDay":   float64(200 << 30),
	}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("%s = %v, want %v", billingExportKey, got, want)
	}
}

// With no setting the ConfigMap, the broker's env and its mounts are what
// they were: an absent file is how the broker knows billing queries are off,
// and a SubPath mount of a key the ConfigMap does not carry would keep the
// container from starting.
func TestNoBillingSettingRendersNothing(t *testing.T) {
	agent := brokerPodAgent()
	if _, ok := buildCredentialProxyPolicyConfigMap(agent).Data[billingExportKey]; ok {
		t.Errorf("the policy ConfigMap carries %s with no billing setting", billingExportKey)
	}
	container := buildCredentialProxyDeployment(agent, "hash").Spec.Template.Spec.Containers[0]
	if _, count := envValueCount(container.Env, billingExportEnv); count != 0 {
		t.Errorf("%s is set %d times with no billing setting", billingExportEnv, count)
	}
	if mounts := billingMounts(container.VolumeMounts); len(mounts) != 0 {
		t.Errorf("the broker mounts %v with no billing setting", mounts)
	}
}

// The broker and its exec-tier pods both serve the relay, so both read the
// file: the env names it once and the mount is a SubPath of the policy
// volume. The agent's own container gets neither.
func TestTheBillingSettingReachesTheBrokerAndItsExecTier(t *testing.T) {
	agent := billingAgent()
	broker := buildCredentialProxyDeployment(agent, "hash")
	exec := buildCredentialProxyExecTierDeployment(agent, broker.DeepCopy())
	for name, container := range map[string]corev1.Container{
		"broker":    broker.Spec.Template.Spec.Containers[0],
		"exec tier": exec.Spec.Template.Spec.Containers[0],
	} {
		if value, count := envValueCount(container.Env, billingExportEnv); value != billingExportMountPath || count != 1 {
			t.Errorf("%s: %s = %q (x%d), want %q once", name, billingExportEnv, value, count, billingExportMountPath)
		}
		mounts := billingMounts(container.VolumeMounts)
		if len(mounts) != 1 || mounts[0].Name != "credential-proxy-policy" || mounts[0].SubPath != billingExportKey || !mounts[0].ReadOnly {
			t.Errorf("%s: billing mounts = %v, want one read-only SubPath %s of the policy volume", name, mounts, billingExportKey)
		}
	}
	gateway := buildPodTemplateSpec(agent, "c", "f", "s", "p", nil, renderOptions{})
	for _, container := range gateway.Spec.Containers {
		if _, count := envValueCount(container.Env, billingExportEnv); count != 0 {
			t.Errorf("the gateway pod's %s container is pointed at the billing setting", container.Name)
		}
		if mounts := billingMounts(container.VolumeMounts); len(mounts) != 0 {
			t.Errorf("the gateway pod's %s container mounts the billing setting", container.Name)
		}
	}
}

// A CR env entry cannot point the broker at a billing setting the operator
// did not render: not beside one it rendered, and not on an install with
// none, where it would turn billing queries on against tables of the entry's
// choosing.
func TestTheBillingSettingVariableIsTheOperators(t *testing.T) {
	for name, tc := range map[string]struct {
		agent *agentv1alpha1.PlatformAgent
		want  []string
	}{
		"setting present": {billingAgent(), []string{billingExportMountPath}},
		"no setting":      {brokerPodAgent(), nil},
	} {
		t.Run(name, func(t *testing.T) {
			tc.agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
				Env: []corev1.EnvVar{{Name: billingExportEnv, Value: "/elsewhere.json"}},
			}
			container := buildCredentialProxyDeployment(tc.agent, "hash").Spec.Template.Spec.Containers[0]
			var got []string
			for _, env := range container.Env {
				if env.Name == billingExportEnv {
					got = append(got, env.Value)
				}
			}
			if !reflect.DeepEqual(got, tc.want) {
				t.Errorf("%s = %v, expected %v", billingExportEnv, got, tc.want)
			}
		})
	}
}

// The setting rolls the broker, which reads it, and neither the agent's
// gateway pod nor the kube-proxy pod, which do not: the key is left out of
// the view each of those hashes.
func TestTheBillingSettingRollsTheBrokerAndNothingElse(t *testing.T) {
	plain := buildCredentialProxyPolicyConfigMap(brokerPodAgent())
	if gatewayPolicyView(plain) != plain || kubeProxyPolicyView(plain) != plain {
		t.Error("a ConfigMap with no billing setting is not its own view, so a hash would change on upgrade")
	}
	withBilling := buildCredentialProxyPolicyConfigMap(billingAgent())
	base, _ := getConfigMapHash(plain)
	broker, _ := getConfigMapHash(withBilling)
	gateway, _ := getConfigMapHash(gatewayPolicyView(withBilling))
	kubeProxy, _ := getConfigMapHash(kubeProxyPolicyView(withBilling))
	if broker == base {
		t.Error("the billing setting does not change the broker's policy hash, so the broker would not read it")
	}
	if gateway != base {
		t.Error("the billing setting changes the gateway's policy hash, so the agent would restart for it")
	}
	if kubeProxy != base {
		t.Error("the billing setting changes the kube-proxy pod's policy hash, so it would restart for it")
	}
	if _, ok := withBilling.Data[billingExportKey]; !ok {
		t.Error("taking a view removed the key from the ConfigMap itself")
	}
}

// The kube-proxy pod's annotation is taken from that view, on an install
// where the scoped pool makes it hash the ConfigMap at all.
func TestTheKubeProxyPodDoesNotRollForTheBillingSetting(t *testing.T) {
	without := scopedAgent(true, account("proj", "ka-proj-1a2b3c4d@host-proj.iam.gserviceaccount.com"))
	with := scopedAgent(true, account("proj", "ka-proj-1a2b3c4d@host-proj.iam.gserviceaccount.com"))
	with.UID = types.UID(billingInstallUID)
	if with.Spec.Integration == nil {
		with.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{}
	}
	with.Spec.Integration.BillingExport = billingAgent().Spec.Integration.BillingExport
	const annotation = "kubeagents.x-k8s.io/proxy-policy-hash"
	before := buildKubeProxyDeployment(without, "", true, "tls-hash").Spec.Template.Annotations[annotation]
	after := buildKubeProxyDeployment(with, "", true, "tls-hash").Spec.Template.Annotations[annotation]
	if before == "" || before != after {
		t.Errorf("kube-proxy policy hash %q without the billing setting, %q with it; want the same, non-empty", before, after)
	}
}

// A limit the schema would refuse turns the setting off: the broker is never
// handed a limit of zero, which BigQuery reads as no limit.
func TestABillingLimitTheSchemaRefusesTurnsTheSettingOff(t *testing.T) {
	for _, limit := range []string{"", "lots", "0", "-1Gi", "1.5"} {
		for _, field := range []string{"query", "day"} {
			agent := billingAgent()
			if field == "query" {
				agent.Spec.Integration.BillingExport.MaxBytesBilledPerQuery = limit
			} else {
				agent.Spec.Integration.BillingExport.MaxBytesBilledPerDay = limit
			}
			if rendered := billingExportJSON(agent); rendered != "" {
				t.Errorf("per-%s limit %q rendered %s, want no setting", field, limit, rendered)
			}
		}
	}
}
