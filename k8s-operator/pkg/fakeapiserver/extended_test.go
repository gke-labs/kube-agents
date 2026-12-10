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

package fakeapiserver

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
)

func TestExtendedResources_WorkloadsDiscoveryAndPartialMetadata(t *testing.T) {
	sizes := Sizes{
		Nodes:          12,
		NodePools:      6,
		Namespaces:     4,
		Pods:           20,
		Services:       10,
		Deployments:    8,
		ReplicaSets:    8,
		StatefulSets:   3,
		DaemonSets:     2,
		Jobs:           5,
		CronJobs:       4,
		HPAs:           4,
		PDBs:           3,
		ResourceQuotas: 4,
		Events:         15,
	}
	s := Start(Options{Seed: 42, Sizes: sizes})
	t.Cleanup(s.Close)

	client, err := kubernetes.NewForConfig(s.Config())
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()

	nodes, err := client.CoreV1().Nodes().List(ctx, metav1.ListOptions{})
	if err != nil {
		t.Fatal(err)
	}
	pools := map[string]struct{}{}
	for _, n := range nodes.Items {
		pools[n.Labels["cloud.google.com/gke-nodepool"]] = struct{}{}
	}
	if len(pools) != sizes.NodePools {
		t.Fatalf("got %d distinct node pools, want %d", len(pools), sizes.NodePools)
	}

	deploys, err := client.AppsV1().Deployments(metav1.NamespaceAll).List(ctx, metav1.ListOptions{})
	if err != nil || len(deploys.Items) != sizes.Deployments {
		t.Fatalf("deployments: len=%d err=%v", len(deploys.Items), err)
	}
	svcs, err := client.CoreV1().Services(metav1.NamespaceAll).List(ctx, metav1.ListOptions{})
	if err != nil || len(svcs.Items) != sizes.Services {
		t.Fatalf("services: len=%d err=%v", len(svcs.Items), err)
	}
	cjs, err := client.BatchV1().CronJobs(metav1.NamespaceAll).List(ctx, metav1.ListOptions{})
	if err != nil || len(cjs.Items) != sizes.CronJobs {
		t.Fatalf("cronjobs: len=%d err=%v", len(cjs.Items), err)
	}
	ver, err := client.Discovery().ServerVersion()
	if err != nil || ver.Major != serverMajorVersion {
		t.Fatalf("version: %+v err=%v", ver, err)
	}

	// Verify fleetshape.go's ?limit=1 PartialObjectMetadataList count contract.
	req := httptest.NewRequest(http.MethodGet, "/apis/apps/v1/deployments?limit=1", nil)
	req.Header.Set("Accept", partialMetadataContentType)
	rec := httptest.NewRecorder()
	s.Handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("partial metadata status=%d body=%s", rec.Code, rec.Body.String())
	}
	var pml metav1.PartialObjectMetadataList
	if err := json.Unmarshal(rec.Body.Bytes(), &pml); err != nil {
		t.Fatal(err)
	}
	if len(pml.Items) != 1 || pml.RemainingItemCount == nil || *pml.RemainingItemCount != int64(sizes.Deployments-1) {
		t.Fatalf("unexpected PartialObjectMetadataList: items=%d remaining=%v", len(pml.Items), pml.RemainingItemCount)
	}
}
