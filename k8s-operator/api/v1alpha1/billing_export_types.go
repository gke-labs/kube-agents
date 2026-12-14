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

package v1alpha1

// BillingExportSpec names the Cloud Billing export tables the credential
// broker may run its catalogue of cost queries against, the project the query
// jobs run in and are billed to, and what a query and a day may cost
// (docs/designs/billing-export-queries.md). Absent, the broker relays nothing
// to BigQuery.
//
// The rules below are the schema's, for the same reason the forge rules are:
// the webhook ships off in the chart, so the schema is the refusal every
// install has. A table named without viewSources is taken to be the raw
// export, which holds every project on the billing account, and needs the
// acknowledgement. BigQuery bills at least 10 MiB for each table a query
// reads, and a view reads each of its sources, so a per-query limit below that
// would refuse every query. The per-day ceiling keeps the limit well inside the
// 64-bit byte count the operator renders for the broker.
// +kubebuilder:validation:XValidation:rule="(has(self.standardTable.viewSources) && size(self.standardTable.viewSources) > 0 && (!has(self.detailedTable) || (has(self.detailedTable.viewSources) && size(self.detailedTable.viewSources) > 0))) || (has(self.acknowledgeWholeAccount) && self.acknowledgeWholeAccount)",message="a billingExport table named without viewSources is the raw export, which holds every project on the billing account: name views over the export, or set acknowledgeWholeAccount: true"
// +kubebuilder:validation:XValidation:rule="quantity(self.maxBytesBilledPerQuery).compareTo(quantity('100Ti')) <= 0",message="billingExport.maxBytesBilledPerQuery may be at most 100Ti"
// +kubebuilder:validation:XValidation:rule="quantity(self.maxBytesBilledPerQuery).asApproximateFloat() >= 10485760.0 * double(has(self.standardTable.viewSources) && size(self.standardTable.viewSources) > 0 ? size(self.standardTable.viewSources) : 1)",message="billingExport.maxBytesBilledPerQuery is below BigQuery's minimum bill for standardTable: 10Mi for each table the query reads, and a view reads each of its viewSources"
// +kubebuilder:validation:XValidation:rule="!has(self.detailedTable) || quantity(self.maxBytesBilledPerQuery).asApproximateFloat() >= 10485760.0 * double(has(self.detailedTable.viewSources) && size(self.detailedTable.viewSources) > 0 ? size(self.detailedTable.viewSources) : 1)",message="billingExport.maxBytesBilledPerQuery is below BigQuery's minimum bill for detailedTable: 10Mi for each table the query reads, and a view reads each of its viewSources"
// +kubebuilder:validation:XValidation:rule="quantity(self.maxBytesBilledPerDay).compareTo(quantity('1000000Ti')) <= 0",message="billingExport.maxBytesBilledPerDay may be at most 1000000Ti"
// +kubebuilder:validation:XValidation:rule="quantity(self.maxBytesBilledPerDay).compareTo(quantity(self.maxBytesBilledPerQuery)) >= 0",message="billingExport.maxBytesBilledPerDay must be at least maxBytesBilledPerQuery"
type BillingExportSpec struct {
	// JobProject is the project the query jobs run in and are billed to: one
	// project id, which may carry a domain prefix (example.com:finops).
	// +kubebuilder:validation:Pattern=`^([a-z0-9][a-z0-9.-]{0,61}[a-z0-9]:)?[a-z][a-z0-9-]{4,28}[a-z0-9]$`
	// +kubebuilder:validation:MaxLength=94
	JobProject string `json:"jobProject"`

	// Location is the BigQuery location of the tables, such as EU or
	// us-central1. A job runs in one location; the broker sends this one.
	// +kubebuilder:validation:Pattern=`^[A-Za-z][A-Za-z0-9-]{1,31}$`
	// +kubebuilder:validation:MaxLength=32
	Location string `json:"location"`

	// StandardTable is the standard usage cost export, or a view over it.
	StandardTable BillingExportTable `json:"standardTable"`

	// DetailedTable is the detailed export with resource-level rows, or a
	// view over it. Absent, the catalogue's queries that need it are refused.
	// +optional
	DetailedTable *BillingExportTable `json:"detailedTable,omitempty"`

	// MaxBytesBilledPerQuery is the most one query may be billed for, as a
	// byte quantity such as 10Gi. It has no default.
	// +kubebuilder:validation:Pattern=`^[1-9][0-9]{0,17}(Ki|Mi|Gi|Ti)?$`
	// +kubebuilder:validation:MaxLength=20
	MaxBytesBilledPerQuery string `json:"maxBytesBilledPerQuery"`

	// MaxBytesBilledPerDay is the most the broker's queries may be billed for
	// in one UTC day, as a byte quantity such as 200Gi. It has no default.
	// +kubebuilder:validation:Pattern=`^[1-9][0-9]{0,17}(Ki|Mi|Gi|Ti)?$`
	// +kubebuilder:validation:MaxLength=20
	MaxBytesBilledPerDay string `json:"maxBytesBilledPerDay"`

	// AcknowledgeWholeAccount accepts that a table named without viewSources
	// is the raw export and exposes the spend of every project on the billing
	// account to everyone who can ask the agent a question.
	// +optional
	AcknowledgeWholeAccount bool `json:"acknowledgeWholeAccount,omitempty"`
}

// BillingExportTable is one table the catalogue reads: the export itself, or
// a view the install made over it. Setting text becomes part of a statement
// only as an identifier the broker quotes, so each part is held to characters
// that need no escaping.
// +kubebuilder:validation:XValidation:rule="(has(self.viewSources) && size(self.viewSources) > 0) == has(self.partitionColumn)",message="a billingExport view names both viewSources, the tables it reads, and partitionColumn, the name under which it exposes the export's partition time; a table that is the export itself names neither"
// +kubebuilder:validation:XValidation:rule="!has(self.viewSources) || !self.viewSources.exists(v, v == self.table)",message="billingExport viewSources lists the tables a view reads, not the view itself"
type BillingExportTable struct {
	// Table is project.dataset.table: a project id (not a project number, and
	// it may carry a domain prefix), a dataset id and a table id, with no
	// wildcard.
	// +kubebuilder:validation:Pattern=`^([a-z0-9][a-z0-9.-]{0,61}[a-z0-9]:)?[a-z][a-z0-9-]{4,28}[a-z0-9]\.[A-Za-z0-9_]{1,128}\.[A-Za-z0-9_]{1,128}$`
	// +kubebuilder:validation:MaxLength=352
	Table string `json:"table"`

	// ViewSources are the tables a view reads, each as project.dataset.table.
	// The broker accepts a dry run that reads exactly the view and these.
	// +optional
	// +listType=set
	// +kubebuilder:validation:MaxItems=16
	// +kubebuilder:validation:items:Pattern=`^([a-z0-9][a-z0-9.-]{0,61}[a-z0-9]:)?[a-z][a-z0-9-]{4,28}[a-z0-9]\.[A-Za-z0-9_]{1,128}\.[A-Za-z0-9_]{1,128}$`
	// +kubebuilder:validation:items:MaxLength=352
	ViewSources []string `json:"viewSources,omitempty"`

	// PartitionColumn is the column under which a view exposes the export's
	// partition time.
	// +optional
	// +kubebuilder:validation:Pattern=`^[A-Za-z_][A-Za-z0-9_]{0,127}$`
	// +kubebuilder:validation:MaxLength=128
	PartitionColumn string `json:"partitionColumn,omitempty"`
}
