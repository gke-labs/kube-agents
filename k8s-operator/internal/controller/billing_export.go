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

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// billingExportKey is the policy ConfigMap key, and the basename the
	// broker reads it under.
	billingExportKey = "billing-export.json"
	// billingExportMountPath is where the broker and its exec-tier pods read
	// the billing setting (docs/designs/billing-export-queries.md).
	billingExportMountPath = "/etc/credential-proxy/" + billingExportKey
	// billingExportEnv names that path to the broker. Unset, the broker
	// relays nothing to BigQuery.
	billingExportEnv = "CREDENTIAL_PROXY_BILLING_EXPORT_FILE"
)

// brokerBillingExportTable is one table as the broker reads it.
type brokerBillingExportTable struct {
	Table           string   `json:"table"`
	ViewSources     []string `json:"viewSources,omitempty"`
	PartitionColumn string   `json:"partitionColumn,omitempty"`
}

// brokerBillingExport is the billing setting as the broker reads it: the
// install's own facts, the two byte limits as plain byte counts, and the
// install's identifier, which goes into every job id so that another identity
// allowed to create jobs in the job project cannot work one out ahead of the
// broker.
type brokerBillingExport struct {
	InstallID              string                    `json:"installId"`
	JobProject             string                    `json:"jobProject"`
	Location               string                    `json:"location"`
	StandardTable          brokerBillingExportTable  `json:"standardTable"`
	DetailedTable          *brokerBillingExportTable `json:"detailedTable,omitempty"`
	MaxBytesBilledPerQuery int64                     `json:"maxBytesBilledPerQuery"`
	MaxBytesBilledPerDay   int64                     `json:"maxBytesBilledPerDay"`
}

// billingExportBytes reads a byte limit the schema admitted. false for a
// value that is not a positive whole number of bytes, which the schema's
// pattern refuses; an object from before the pattern, or written past it,
// turns the setting off instead of handing the broker a limit of zero.
func billingExportBytes(limit string) (int64, bool) {
	quantity, err := resource.ParseQuantity(limit)
	if err != nil {
		return 0, false
	}
	bytes, ok := quantity.AsInt64()
	return bytes, ok && bytes > 0
}

func brokerBillingExportTableOf(table agentv1alpha1.BillingExportTable) brokerBillingExportTable {
	return brokerBillingExportTable{
		Table:           table.Table,
		ViewSources:     table.ViewSources,
		PartitionColumn: table.PartitionColumn,
	}
}

// billingExportJSON renders the billing setting for the broker, or "" when
// the install has none. No error return, for the reason scopedSAPoolJSON
// gives.
func billingExportJSON(agent *agentv1alpha1.PlatformAgent) string {
	if agent.Spec.Integration == nil || agent.Spec.Integration.BillingExport == nil {
		return ""
	}
	setting := agent.Spec.Integration.BillingExport
	perQuery, ok := billingExportBytes(setting.MaxBytesBilledPerQuery)
	if !ok {
		return ""
	}
	perDay, ok := billingExportBytes(setting.MaxBytesBilledPerDay)
	if !ok {
		return ""
	}
	document := brokerBillingExport{
		InstallID:              string(agent.UID),
		JobProject:             setting.JobProject,
		Location:               setting.Location,
		StandardTable:          brokerBillingExportTableOf(setting.StandardTable),
		MaxBytesBilledPerQuery: perQuery,
		MaxBytesBilledPerDay:   perDay,
	}
	if setting.DetailedTable != nil {
		detailed := brokerBillingExportTableOf(*setting.DetailedTable)
		document.DetailedTable = &detailed
	}
	rendered, _ := json.Marshal(document)
	return string(rendered)
}

// buildBillingExportEnv points the broker at the billing setting. Unset when
// there is none, which the broker reads as "no billing queries".
func buildBillingExportEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if billingExportJSON(agent) == "" {
		return nil
	}
	return []corev1.EnvVar{{Name: billingExportEnv, Value: billingExportMountPath}}
}

// buildBillingExportVolumeMounts mounts the billing setting: a SubPath of the
// policy ConfigMap, so it appears and disappears with the key, as the forge
// configuration's does. The broker's exec-tier pods serve the relay too and
// keep this mount.
func buildBillingExportVolumeMounts(agent *agentv1alpha1.PlatformAgent) []corev1.VolumeMount {
	if billingExportJSON(agent) == "" {
		return nil
	}
	return []corev1.VolumeMount{{
		Name: "credential-proxy-policy", MountPath: billingExportMountPath, SubPath: billingExportKey, ReadOnly: true,
	}}
}

// kubeProxyPolicyView is the policy ConfigMap as the kube-proxy pod's hash
// annotation reads it: without the billing setting, which only the broker and
// its exec-tier pods read. Without the key it is the ConfigMap itself, so
// that annotation is what it always was.
func kubeProxyPolicyView(cm *corev1.ConfigMap) *corev1.ConfigMap {
	if _, ok := cm.Data[billingExportKey]; !ok {
		return cm
	}
	view := cm.DeepCopy()
	delete(view.Data, billingExportKey)
	return view
}
