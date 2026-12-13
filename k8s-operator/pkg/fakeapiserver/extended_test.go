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

	// Single-object GET on Pod (base-36 suffix) returns the Pod with OwnerReferences,
	// both as full Pod and as PartialObjectMetadata.
	podName, podNS := s.Generator().PodName(3)
	gotPod, err := client.CoreV1().Pods(podNS).Get(ctx, podName, metav1.GetOptions{})
	if err != nil || gotPod.Name != podName || len(gotPod.OwnerReferences) == 0 {
		t.Fatalf("pod get (%s/%s): pod=%v err=%v", podNS, podName, gotPod, err)
	}
	reqMeta := httptest.NewRequest(http.MethodGet, "/api/v1/namespaces/"+podNS+"/pods/"+podName, nil)
	reqMeta.Header.Set("Accept", partialMetadataObjContentType)
	recMeta := httptest.NewRecorder()
	s.Handler.ServeHTTP(recMeta, reqMeta)
	if recMeta.Code != http.StatusOK {
		t.Fatalf("pod partial metadata status=%d body=%s", recMeta.Code, recMeta.Body.String())
	}
	var pm metav1.PartialObjectMetadata
	if err := json.Unmarshal(recMeta.Body.Bytes(), &pm); err != nil {
		t.Fatal(err)
	}
	if pm.Kind != "PartialObjectMetadata" || pm.Name != podName || len(pm.OwnerReferences) == 0 {
		t.Fatalf("unexpected PartialObjectMetadata: %+v", pm)
	}

	// Cluster-scoped single-object GETs on Node and Namespace.
	nodeName := s.Generator().NodeName(2)
	gotNode, err := client.CoreV1().Nodes().Get(ctx, nodeName, metav1.GetOptions{})
	if err != nil || gotNode.Name != nodeName {
		t.Fatalf("node get (%s): node=%v err=%v", nodeName, gotNode, err)
	}
	gotNS, err := client.CoreV1().Namespaces().Get(ctx, "team-1", metav1.GetOptions{})
	if err != nil || gotNS.Name != "team-1" {
		t.Fatalf("namespace get: ns=%v err=%v", gotNS, err)
	}

	// Namespaced list returns only objects in the requested namespace.
	nsDeploys, err := client.AppsV1().Deployments("team-1").List(ctx, metav1.ListOptions{})
	if err != nil || len(nsDeploys.Items) == 0 {
		t.Fatalf("namespaced deployments list: len=%d err=%v", len(nsDeploys.Items), err)
	}
	for _, d := range nsDeploys.Items {
		if d.Namespace != "team-1" {
			t.Fatalf("namespaced list returned wrong namespace %q", d.Namespace)
		}
	}
}
