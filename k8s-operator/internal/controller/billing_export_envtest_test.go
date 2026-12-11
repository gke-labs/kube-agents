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
	"context"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// TestBillingExportSchemaRulesEnvtest pins the schema rules on
// spec.integration.billingExport against a real API server. The webhook ships
// off in the chart, so the schema is the refusal every install has, and no
// unit test evaluates CEL or a pattern: a dropped marker would otherwise let
// through a raw export with no acknowledgement, a per-query limit BigQuery
// would refuse every query under, or setting text that is not a plain
// identifier.
func TestBillingExportSchemaRulesEnvtest(t *testing.T) {
	cl, _ := startEnvtest(t)
	ctx := context.Background()

	const namespace = "billing-export"
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}}); err != nil {
		t.Fatalf("creating namespace: %v", err)
	}
	newAgent := func(name string, billing agentv1alpha1.BillingExportSpec) *agentv1alpha1.PlatformAgent {
		return &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Harness: &agentv1alpha1.HarnessSpec{
					ProjectID:   envtestHarnessProject,
					Location:    envtestHarnessLocation,
					ClusterName: envtestHarnessCluster,
				},
				Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{BillingExport: &billing},
			},
		}
	}

	const (
		standard = "finops-prod.billing.gcp_billing_export_v1_0123AB_456CDE_789F01"
		detailed = "finops-prod.billing.gcp_billing_export_resource_v1_0123AB_456CDE_789F01"
		view     = "finops-views.agent.billing_standard"
	)
	// The smallest setting the schema admits: the raw export, acknowledged.
	raw := func(change func(*agentv1alpha1.BillingExportSpec)) agentv1alpha1.BillingExportSpec {
		spec := agentv1alpha1.BillingExportSpec{
			JobProject:              "finops-queries",
			Location:                "EU",
			StandardTable:           agentv1alpha1.BillingExportTable{Table: standard},
			MaxBytesBilledPerQuery:  "10Gi",
			MaxBytesBilledPerDay:    "200Gi",
			AcknowledgeWholeAccount: true,
		}
		if change != nil {
			change(&spec)
		}
		return spec
	}
	viewTable := agentv1alpha1.BillingExportTable{
		Table: view, ViewSources: []string{standard}, PartitionColumn: "export_partition_time"}

	refused := map[string]struct {
		billing agentv1alpha1.BillingExportSpec
		message string
	}{
		"raw-unacknowledged": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.AcknowledgeWholeAccount = false
		}), "set acknowledgeWholeAccount: true"},
		// One view does not excuse a raw table beside it.
		"raw-detailed-beside-a-view": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.AcknowledgeWholeAccount = false
			s.StandardTable = viewTable
			s.DetailedTable = &agentv1alpha1.BillingExportTable{Table: detailed}
		}), "set acknowledgeWholeAccount: true"},
		"below-the-minimum-bill": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.MaxBytesBilledPerQuery = "9Mi"
		}), "below BigQuery's minimum bill for standardTable"},
		// A view reads each of its sources, and each is billed its minimum.
		"below-the-minimum-for-two-sources": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.StandardTable = agentv1alpha1.BillingExportTable{Table: view,
				ViewSources: []string{standard, detailed}, PartitionColumn: "export_partition_time"}
			s.MaxBytesBilledPerQuery = "10Mi"
		}), "below BigQuery's minimum bill for standardTable"},
		"below-the-minimum-for-the-detailed-view": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.DetailedTable = &agentv1alpha1.BillingExportTable{Table: view,
				ViewSources: []string{standard, detailed}, PartitionColumn: "export_partition_time"}
			s.MaxBytesBilledPerQuery = "10Mi"
		}), "below BigQuery's minimum bill for detailedTable"},
		"over-the-ceiling": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.MaxBytesBilledPerQuery = "101Ti"
			s.MaxBytesBilledPerDay = "200Ti"
		}), "may be at most 100Ti"},
		"day-over-the-ceiling": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.MaxBytesBilledPerDay = "9000000Ti"
		}), "maxBytesBilledPerDay may be at most 1000000Ti"},
		"day-below-query": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.MaxBytesBilledPerDay = "1Gi"
		}), "must be at least maxBytesBilledPerQuery"},
		"not-a-quantity": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.MaxBytesBilledPerQuery = "lots"
		}), "maxBytesBilledPerQuery"},
		// A dry run answers with the project id whichever was written, so a
		// number would never match the table check.
		"project-number": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.StandardTable.Table = "123456789012.billing.gcp_billing_export_v1_X"
		}), "standardTable.table"},
		"wildcard": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.StandardTable.Table = "finops-prod.billing.gcp_billing_export_v1_*"
		}), "standardTable.table"},
		"backtick": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.StandardTable.Table = "finops-prod.billing.t`"
		}), "standardTable.table"},
		"two-parts": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.StandardTable.Table = "billing.gcp_billing_export_v1_X"
		}), "standardTable.table"},
		"job-project-number": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.JobProject = "123456789012"
		}), "jobProject"},
		"location-with-a-space": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.Location = "EU west"
		}), "location"},
		"view-without-its-partition-column": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.StandardTable = agentv1alpha1.BillingExportTable{Table: view, ViewSources: []string{standard}}
		}), "names both viewSources"},
		"partition-column-on-the-export-itself": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.StandardTable.PartitionColumn = "export_partition_time"
		}), "names both viewSources"},
		"partition-column-not-a-name": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.StandardTable = agentv1alpha1.BillingExportTable{Table: view, ViewSources: []string{standard},
				PartitionColumn: "t; DROP"}
		}), "partitionColumn"},
		"view-listing-itself": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.StandardTable = agentv1alpha1.BillingExportTable{Table: view, ViewSources: []string{view},
				PartitionColumn: "export_partition_time"}
		}), "not the view itself"},
		"view-source-with-a-wildcard": {raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.StandardTable = agentv1alpha1.BillingExportTable{Table: view,
				ViewSources: []string{"finops-prod.billing.*"}, PartitionColumn: "export_partition_time"}
		}), "viewSources"},
	}
	for name, tc := range refused {
		err := cl.Create(ctx, newAgent(name, tc.billing))
		if !apierrors.IsInvalid(err) || !strings.Contains(err.Error(), tc.message) {
			t.Errorf("creating a PlatformAgent (%s) = %v, want the schema's Invalid refusal %q", name, err, tc.message)
		}
	}

	for name, billing := range map[string]agentv1alpha1.BillingExportSpec{
		"raw-acknowledged": raw(nil),
		"raw-both-tables": raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.DetailedTable = &agentv1alpha1.BillingExportTable{Table: detailed}
		}),
		// Views need no acknowledgement.
		"views": raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.AcknowledgeWholeAccount = false
			s.StandardTable = viewTable
			s.DetailedTable = &agentv1alpha1.BillingExportTable{Table: "finops-views.agent.billing_detailed",
				ViewSources: []string{detailed}, PartitionColumn: "export_partition_time"}
		}),
		"two-sources-at-their-minimum": raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.StandardTable = agentv1alpha1.BillingExportTable{Table: view,
				ViewSources: []string{standard, detailed}, PartitionColumn: "export_partition_time"}
			s.MaxBytesBilledPerQuery = "20Mi"
		}),
		"at-the-floor-and-the-ceiling": raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.MaxBytesBilledPerQuery = "100Ti"
			s.MaxBytesBilledPerDay = "100Ti"
		}),
		"bytes-as-a-plain-number": raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.MaxBytesBilledPerQuery = "10485760"
			s.MaxBytesBilledPerDay = "10485760"
		}),
		"domain-scoped-projects": raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.JobProject = "example.com:finops-queries"
			s.StandardTable.Table = "example.com:finops-prod.billing.gcp_billing_export_v1_X"
		}),
		"a-regional-location": raw(func(s *agentv1alpha1.BillingExportSpec) {
			s.Location = "europe-west4"
		}),
	} {
		if err := cl.Create(ctx, newAgent(name, billing)); err != nil {
			t.Errorf("creating a PlatformAgent (%s): %v, want it admitted", name, err)
		}
	}
}
