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
	"encoding/json"
	"net/http"
	"strconv"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	autoscalingv2 "k8s.io/api/autoscaling/v2"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	policyv1 "k8s.io/api/policy/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/version"
)

const (
	versionPath         = "/version"
	apiPath             = "/api"
	apiV1Path           = "/api/v1"
	apisPath            = "/apis"
	apisAppsV1Path      = "/apis/apps/v1"
	apisBatchV1Path     = "/apis/batch/v1"
	apisAutoscalingPath = "/apis/autoscaling/v2"
	apisPolicyV1Path    = "/apis/policy/v1"

	namespacesPath     = "/api/v1/namespaces"
	servicesPath       = "/api/v1/services"
	resourceQuotasPath = "/api/v1/resourcequotas"
	redactedKindPath   = "/api/v1/secrets"
	deploymentsPath    = "/apis/apps/v1/deployments"
	replicaSetsPath    = "/apis/apps/v1/replicasets"
	statefulSetsPath   = "/apis/apps/v1/statefulsets"
	daemonSetsPath     = "/apis/apps/v1/daemonsets"
	jobsPath           = "/apis/batch/v1/jobs"
	cronJobsPath       = "/apis/batch/v1/cronjobs"
	hpasPath           = "/apis/autoscaling/v2/horizontalpodautoscalers"
	pdbsPath           = "/apis/policy/v1/poddisruptionbudgets"

	partialMetadataMarker         = "as=PartialObjectMetadataList"
	partialMetadataContentType    = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"
	partialMetadataObjMarker      = "as=PartialObjectMetadata"
	partialMetadataObjContentType = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"
	serverMajorVersion            = "1"

	// The kinds of the discovery and metadata documents the fake writes.
	partialMetadataKind     = "PartialObjectMetadata"
	partialMetadataListKind = "PartialObjectMetadataList"
	apiVersionsKind         = "APIVersions"
	apiResourceListKind     = "APIResourceList"
	apiGroupListKind        = "APIGroupList"
	// nameIndexSeparator precedes the index that ends a generated name.
	nameIndexSeparator = "-"
	serverMinorVersion = "34"
	serverGitVersion   = "v1.34.1-gke.1000000"
	serverPlatform     = "linux/amd64"
)

// readVerbs is what discovery advertises for every kind: the fake serves reads
// and no writes. Shared and never modified.
var readVerbs = metav1.Verbs{"get", "list", "watch"}

func wantsPartialMetadataList(accept string) bool {
	return strings.Contains(accept, partialMetadataMarker)
}

func wantsPartialMetadata(accept string) bool {
	return strings.Contains(accept, partialMetadataObjMarker)
}

func partialMetaFrom(acc metav1.Object) metav1.PartialObjectMetadata {
	return metav1.PartialObjectMetadata{
		TypeMeta: metav1.TypeMeta{
			APIVersion: metav1.SchemeGroupVersion.String(),
			Kind:       partialMetadataKind,
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:              acc.GetName(),
			Namespace:         acc.GetNamespace(),
			UID:               acc.GetUID(),
			ResourceVersion:   acc.GetResourceVersion(),
			CreationTimestamp: acc.GetCreationTimestamp(),
			Labels:            acc.GetLabels(),
			Annotations:       acc.GetAnnotations(),
			OwnerReferences:   acc.GetOwnerReferences(),
		},
	}
}

func writePartialMetadata(w http.ResponseWriter, obj runtime.Object) error {
	acc, err := meta.Accessor(obj)
	if err != nil {
		return err
	}
	out := partialMetaFrom(acc)
	w.Header().Set(contentTypeHeader, partialMetadataObjContentType)
	w.WriteHeader(http.StatusOK)
	return json.NewEncoder(w).Encode(&out)
}

func writePartialMetadataList(w http.ResponseWriter, items []runtime.Object, lm metav1.ListMeta) error {
	out := metav1.PartialObjectMetadataList{
		TypeMeta: metav1.TypeMeta{
			APIVersion: metav1.SchemeGroupVersion.String(),
			Kind:       partialMetadataListKind,
		},
		ListMeta: lm,
		Items:    make([]metav1.PartialObjectMetadata, 0, len(items)),
	}
	for _, obj := range items {
		acc, err := meta.Accessor(obj)
		if err != nil {
			continue
		}
		out.Items = append(out.Items, partialMetaFrom(acc))
	}
	w.Header().Set(contentTypeHeader, partialMetadataContentType)
	w.WriteHeader(http.StatusOK)
	return json.NewEncoder(w).Encode(&out)
}

func decimalSuffixIndex(name string) (int, bool) {
	dash := strings.LastIndex(name, nameIndexSeparator)
	if dash < 0 || dash == len(name)-1 {
		return 0, false
	}
	idx, err := strconv.Atoi(name[dash+1:])
	if err != nil || idx < 0 {
		return 0, false
	}
	return idx, true
}

func (h *Handler) serveDiscovery(w http.ResponseWriter, r *http.Request) bool {
	if r.Method != http.MethodGet {
		return false
	}
	var payload any
	switch r.URL.Path {
	case versionPath:
		payload = version.Info{
			Major:      serverMajorVersion,
			Minor:      serverMinorVersion,
			GitVersion: serverGitVersion,
			Platform:   serverPlatform,
		}
	case apiPath:
		payload = metav1.APIVersions{
			TypeMeta: metav1.TypeMeta{Kind: apiVersionsKind},
			Versions: []string{apiVersionV1},
		}
	case apiV1Path:
		payload = metav1.APIResourceList{
			TypeMeta:     metav1.TypeMeta{Kind: apiResourceListKind},
			GroupVersion: apiVersionV1,
			APIResources: []metav1.APIResource{
				{Name: "namespaces", SingularName: "namespace", Namespaced: false, Kind: "Namespace", Verbs: readVerbs},
				{Name: "nodes", SingularName: "node", Namespaced: false, Kind: "Node", Verbs: readVerbs},
				{Name: "pods", SingularName: "pod", Namespaced: true, Kind: "Pod", Verbs: readVerbs},
				{Name: "services", SingularName: "service", Namespaced: true, Kind: "Service", Verbs: readVerbs},
				{Name: "events", SingularName: "event", Namespaced: true, Kind: "Event", Verbs: readVerbs},
				{Name: "resourcequotas", SingularName: "resourcequota", Namespaced: true, Kind: "ResourceQuota", Verbs: readVerbs},
				{Name: "secrets", SingularName: "secret", Namespaced: true, Kind: "Secret", Verbs: readVerbs},
			},
		}
	case apisPath:
		payload = metav1.APIGroupList{
			TypeMeta: metav1.TypeMeta{Kind: apiGroupListKind, APIVersion: apiVersionV1},
			Groups: []metav1.APIGroup{
				apiGroup(appsv1.GroupName, appsv1.SchemeGroupVersion.Version),
				apiGroup(batchv1.GroupName, batchv1.SchemeGroupVersion.Version),
				apiGroup(autoscalingv2.GroupName, autoscalingv2.SchemeGroupVersion.Version),
				apiGroup(policyv1.GroupName, policyv1.SchemeGroupVersion.Version),
			},
		}
	case apisAppsV1Path:
		payload = metav1.APIResourceList{
			TypeMeta:     metav1.TypeMeta{Kind: apiResourceListKind, APIVersion: apiVersionV1},
			GroupVersion: appsv1.SchemeGroupVersion.String(),
			APIResources: []metav1.APIResource{
				{Name: "deployments", SingularName: "deployment", Namespaced: true, Kind: "Deployment", Verbs: readVerbs},
				{Name: "replicasets", SingularName: "replicaset", Namespaced: true, Kind: "ReplicaSet", Verbs: readVerbs},
				{Name: "statefulsets", SingularName: "statefulset", Namespaced: true, Kind: "StatefulSet", Verbs: readVerbs},
				{Name: "daemonsets", SingularName: "daemonset", Namespaced: true, Kind: "DaemonSet", Verbs: readVerbs},
			},
		}
	case apisBatchV1Path:
		payload = metav1.APIResourceList{
			TypeMeta:     metav1.TypeMeta{Kind: apiResourceListKind, APIVersion: apiVersionV1},
			GroupVersion: batchv1.SchemeGroupVersion.String(),
			APIResources: []metav1.APIResource{
				{Name: "jobs", SingularName: "job", Namespaced: true, Kind: "Job", Verbs: readVerbs},
				{Name: "cronjobs", SingularName: "cronjob", Namespaced: true, Kind: "CronJob", Verbs: readVerbs},
			},
		}
	case apisAutoscalingPath:
		payload = metav1.APIResourceList{
			TypeMeta:     metav1.TypeMeta{Kind: apiResourceListKind, APIVersion: apiVersionV1},
			GroupVersion: autoscalingv2.SchemeGroupVersion.String(),
			APIResources: []metav1.APIResource{
				{Name: "horizontalpodautoscalers", SingularName: "horizontalpodautoscaler", Namespaced: true, Kind: "HorizontalPodAutoscaler", Verbs: readVerbs},
			},
		}
	case apisPolicyV1Path:
		payload = metav1.APIResourceList{
			TypeMeta:     metav1.TypeMeta{Kind: apiResourceListKind, APIVersion: apiVersionV1},
			GroupVersion: policyv1.SchemeGroupVersion.String(),
			APIResources: []metav1.APIResource{
				{Name: "poddisruptionbudgets", SingularName: "poddisruptionbudget", Namespaced: true, Kind: "PodDisruptionBudget", Verbs: readVerbs},
			},
		}
	default:
		return false
	}
	w.Header().Set(contentTypeHeader, runtime.ContentTypeJSON)
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(payload)
	return true
}

func apiGroup(name, ver string) metav1.APIGroup {
	gv := metav1.GroupVersionForDiscovery{GroupVersion: name + "/" + ver, Version: ver}
	return metav1.APIGroup{
		Name:             name,
		Versions:         []metav1.GroupVersionForDiscovery{gv},
		PreferredVersion: gv,
	}
}

func extendedKinds(gen *Generator, sizes Sizes) []*kind {
	nsCount := sizes.Namespaces
	// A namespace is served for every namespaced object the cluster holds,
	// Pods and Events included, so a client that lists Namespaces and walks
	// each one reaches them.
	hasNamespaced := sizes.Pods > 0 || sizes.Events > 0 ||
		sizes.Services > 0 || sizes.Deployments > 0 ||
		sizes.ReplicaSets > 0 || sizes.StatefulSets > 0 || sizes.DaemonSets > 0 ||
		sizes.Jobs > 0 || sizes.CronJobs > 0 || sizes.HPAs > 0 ||
		sizes.PDBs > 0 || sizes.ResourceQuotas > 0 || sizes.Secrets > 0
	if nsCount == 0 && hasNamespaced {
		nsCount = gen.effectiveNamespaceCount()
	}
	return []*kind{
		{
			path: namespacesPath, gv: corev1.SchemeGroupVersion, count: nsCount,
			namespaced: false, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.Namespace(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &corev1.NamespaceList{ListMeta: lm, Items: make([]corev1.Namespace, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*corev1.Namespace)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &corev1.Namespace{} },
		},
		{
			path: servicesPath, gv: corev1.SchemeGroupVersion, count: sizes.Services,
			namespaced: true, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.Service(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &corev1.ServiceList{ListMeta: lm, Items: make([]corev1.Service, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*corev1.Service)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &corev1.Service{} },
		},
		{
			path: resourceQuotasPath, gv: corev1.SchemeGroupVersion, count: sizes.ResourceQuotas,
			namespaced: true, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.ResourceQuota(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &corev1.ResourceQuotaList{ListMeta: lm, Items: make([]corev1.ResourceQuota, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*corev1.ResourceQuota)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &corev1.ResourceQuota{} },
		},
		{
			path: redactedKindPath, gv: corev1.SchemeGroupVersion, count: sizes.Secrets,
			namespaced: true, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.Secret(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &corev1.SecretList{ListMeta: lm, Items: make([]corev1.Secret, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*corev1.Secret)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &corev1.Secret{} },
		},
		{
			path: deploymentsPath, gv: appsv1.SchemeGroupVersion, count: sizes.Deployments,
			namespaced: true, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.Deployment(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &appsv1.DeploymentList{ListMeta: lm, Items: make([]appsv1.Deployment, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*appsv1.Deployment)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &appsv1.Deployment{} },
		},
		{
			path: replicaSetsPath, gv: appsv1.SchemeGroupVersion, count: sizes.ReplicaSets,
			namespaced: true, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.ReplicaSet(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &appsv1.ReplicaSetList{ListMeta: lm, Items: make([]appsv1.ReplicaSet, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*appsv1.ReplicaSet)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &appsv1.ReplicaSet{} },
		},
		{
			path: statefulSetsPath, gv: appsv1.SchemeGroupVersion, count: sizes.StatefulSets,
			namespaced: true, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.StatefulSet(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &appsv1.StatefulSetList{ListMeta: lm, Items: make([]appsv1.StatefulSet, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*appsv1.StatefulSet)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &appsv1.StatefulSet{} },
		},
		{
			path: daemonSetsPath, gv: appsv1.SchemeGroupVersion, count: sizes.DaemonSets,
			namespaced: true, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.DaemonSet(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &appsv1.DaemonSetList{ListMeta: lm, Items: make([]appsv1.DaemonSet, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*appsv1.DaemonSet)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &appsv1.DaemonSet{} },
		},
		{
			path: jobsPath, gv: batchv1.SchemeGroupVersion, count: sizes.Jobs,
			namespaced: true, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.Job(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &batchv1.JobList{ListMeta: lm, Items: make([]batchv1.Job, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*batchv1.Job)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &batchv1.Job{} },
		},
		{
			path: cronJobsPath, gv: batchv1.SchemeGroupVersion, count: sizes.CronJobs,
			namespaced: true, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.CronJob(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &batchv1.CronJobList{ListMeta: lm, Items: make([]batchv1.CronJob, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*batchv1.CronJob)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &batchv1.CronJob{} },
		},
		{
			path: hpasPath, gv: autoscalingv2.SchemeGroupVersion, count: sizes.HPAs,
			namespaced: true, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.HPA(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &autoscalingv2.HorizontalPodAutoscalerList{ListMeta: lm, Items: make([]autoscalingv2.HorizontalPodAutoscaler, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*autoscalingv2.HorizontalPodAutoscaler)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &autoscalingv2.HorizontalPodAutoscaler{} },
		},
		{
			path: pdbsPath, gv: policyv1.SchemeGroupVersion, count: sizes.PDBs,
			namespaced: true, indexOf: decimalSuffixIndex,
			generate: func(i int) runtime.Object { return gen.PDB(i) },
			newList: func(items []runtime.Object, lm metav1.ListMeta) runtime.Object {
				list := &policyv1.PodDisruptionBudgetList{ListMeta: lm, Items: make([]policyv1.PodDisruptionBudget, len(items))}
				for i, o := range items {
					list.Items[i] = *o.(*policyv1.PodDisruptionBudget)
				}
				return list
			},
			newEmpty: func() runtime.Object { return &policyv1.PodDisruptionBudget{} },
		},
	}
}
