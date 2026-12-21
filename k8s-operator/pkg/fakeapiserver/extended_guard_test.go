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
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	k8sruntime "k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/watch"
	"k8s.io/client-go/kubernetes"
)

// extended is a cluster with a different count of every kind, so a list that
// returned another kind's objects would return the wrong number.
var extended = Sizes{
	Nodes: 12, NodePools: 6, Namespaces: 4, Pods: 20, Events: 15,
	Services: 10, Deployments: 8, ReplicaSets: 9, StatefulSets: 3, DaemonSets: 2,
	Jobs: 5, CronJobs: 6, HPAs: 7, PDBs: 11, ResourceQuotas: 13, Secrets: 14,
}

// getDeadline bounds one direct request. A path the fake wrongly serves as a
// watch would otherwise hold the test until the suite's own timeout.
const getDeadline = 5 * time.Second

// get asks a Handler directly, with no socket, the way a router embedding it
// does, and returns the status and the body.
func get(t *testing.T, h http.Handler, path string) *httptest.ResponseRecorder {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), getDeadline)
	defer cancel()
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil).WithContext(ctx))
	return rec
}

func itemCount(t *testing.T, rec *httptest.ResponseRecorder) int {
	t.Helper()
	var list struct {
		Items []json.RawMessage `json:"items"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &list); err != nil {
		t.Fatalf("decoding a list: %v: %s", err, rec.Body.String())
	}
	return len(list.Items)
}

// Every registered kind lists exactly the count its Sizes field asks for, from
// a Handler that was never given a listener.
func TestHandler_EveryKindListsItsCount(t *testing.T) {
	h := NewHandler(Options{Seed: 7, Sizes: extended})
	for path, want := range map[string]int{
		nodesPath:          extended.Nodes,
		podsPath:           extended.Pods,
		eventsPath:         extended.Events,
		namespacesPath:     extended.Namespaces,
		servicesPath:       extended.Services,
		resourceQuotasPath: extended.ResourceQuotas,
		redactedKindPath:   extended.Secrets,
		deploymentsPath:    extended.Deployments,
		replicaSetsPath:    extended.ReplicaSets,
		statefulSetsPath:   extended.StatefulSets,
		daemonSetsPath:     extended.DaemonSets,
		jobsPath:           extended.Jobs,
		cronJobsPath:       extended.CronJobs,
		hpasPath:           extended.HPAs,
		pdbsPath:           extended.PDBs,
	} {
		rec := get(t, h, path)
		if rec.Code != http.StatusOK {
			t.Errorf("%s: status %d: %s", path, rec.Code, rec.Body.String())
			continue
		}
		if got := itemCount(t, rec); got != want {
			t.Errorf("%s: %d items, want %d", path, got, want)
		}
	}
}

// A cluster sized by Nodes, Pods and Events alone still serves the Namespaces
// those Pods and Events live in, so a client that lists Namespaces and walks
// each one reaches every Pod.
func TestNamespaces_CoverThePodsOfAThreeFieldCluster(t *testing.T) {
	s := startSmall(t, 3)
	client, err := kubernetes.NewForConfig(s.Config())
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	namespaces, err := client.CoreV1().Namespaces().List(ctx, metav1.ListOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(namespaces.Items) != namespaceCount {
		t.Fatalf("%d namespaces, want the default %d", len(namespaces.Items), namespaceCount)
	}
	pods := 0
	for _, ns := range namespaces.Items {
		list, err := client.CoreV1().Pods(ns.Name).List(ctx, metav1.ListOptions{})
		if err != nil {
			t.Fatal(err)
		}
		pods += len(list.Items)
	}
	if pods != small.Pods {
		t.Errorf("walking the namespaces reached %d pods, want %d", pods, small.Pods)
	}
	_, podNamespace := s.Generator().PodName(0)
	if _, err := client.CoreV1().Namespaces().Get(ctx, podNamespace, metav1.GetOptions{}); err != nil {
		t.Errorf("the namespace of pod 0 (%s): %v", podNamespace, err)
	}
}

// A path the API server would not serve is not found: a namespaced path of a
// cluster-scoped kind, a named get of a namespaced kind with no namespace, a
// name in another namespace, a name the generator never produced, and a path
// whose namespace segment is empty, which must not read as every namespace.
func TestGet_RefusesWhatTheClusterDoesNotHold(t *testing.T) {
	h := NewHandler(Options{Seed: 7, Sizes: extended})
	podName, podNamespace := h.gen.PodName(3)
	otherNamespace := fmt.Sprintf(namespaceFormat, 0)
	if otherNamespace == podNamespace {
		otherNamespace = fmt.Sprintf(namespaceFormat, 1)
	}
	deployment := h.gen.Deployment(0)
	pastTheLast := fmt.Sprintf(deploymentNameFormat, extended.Deployments)

	found := []string{
		"/api/v1/namespaces/" + podNamespace + "/pods/" + podName,
		"/api/v1/nodes/" + h.gen.NodeName(2),
		"/apis/apps/v1/namespaces/" + deployment.Namespace + "/deployments/" + deployment.Name,
	}
	for _, path := range found {
		if rec := get(t, h, path); rec.Code != http.StatusOK {
			t.Errorf("%s: status %d, want 200", path, rec.Code)
		}
	}
	missing := map[string]string{
		"a namespaced path of a cluster-scoped kind":  "/api/v1/namespaces/" + podNamespace + "/nodes",
		"a named pod with no namespace":               "/api/v1/pods/" + podName,
		"a pod named in another namespace":            "/api/v1/namespaces/" + otherNamespace + "/pods/" + podName,
		"a pod name the generator never produced":     "/api/v1/namespaces/" + podNamespace + "/pods/" + podName + "x",
		"a node name the generator never produced":    "/api/v1/nodes/" + h.gen.NodeName(2) + "x",
		"a deployment index past the last":            "/apis/apps/v1/namespaces/" + deployment.Namespace + "/deployments/" + pastTheLast,
		"a deployment named in another namespace":     "/apis/apps/v1/namespaces/not-a-namespace/deployments/" + deployment.Name,
		"a resource of a group the fake does not own": "/apis/apps/v1/widgets",
		"a list with an empty namespace segment":      "/api/v1/namespaces//pods",
		"a watch with an empty namespace segment":     "/api/v1/namespaces//events?watch=true",
		"a get with an empty namespace segment":       "/api/v1/namespaces//pods/" + podName,
	}
	for what, path := range missing {
		if rec := get(t, h, path); rec.Code != http.StatusNotFound {
			t.Errorf("%s (%s): status %d, want 404", what, path, rec.Code)
		}
	}
}

// ThrottleEveryN answers every N-th read with a 429 carrying its own
// Retry-After, and arming it leaves ThrottleFirst's Retry-After alone.
func TestThrottleEveryN_FiresOnEveryNthRequestWithItsOwnRetryAfter(t *testing.T) {
	const (
		everyN          = 2
		everyNRetry     = 3 * time.Second
		firstRetry      = 7 * time.Second
		everyNRetryText = "3"
		firstRetryText  = "7"
	)
	h := NewHandler(Options{Seed: 7, Sizes: extended})
	h.ThrottleFirst(1, firstRetry)
	h.ThrottleEveryN(everyN, everyNRetry)

	first := get(t, h, eventsPath+"?limit=1")
	if first.Code != http.StatusTooManyRequests || first.Header().Get(retryAfterHeader) != firstRetryText {
		t.Fatalf("the first Event request: status %d, Retry-After %q; want 429 and %q",
			first.Code, first.Header().Get(retryAfterHeader), firstRetryText)
	}
	var codes []int
	for i := 0; i < 2*everyN; i++ {
		rec := get(t, h, nodesPath+"?limit=1")
		codes = append(codes, rec.Code)
		if rec.Code == http.StatusTooManyRequests && rec.Header().Get(retryAfterHeader) != everyNRetryText {
			t.Errorf("request %d: Retry-After %q, want %q", i, rec.Header().Get(retryAfterHeader), everyNRetryText)
		}
	}
	want := []int{http.StatusOK, http.StatusTooManyRequests, http.StatusOK, http.StatusTooManyRequests}
	if fmt.Sprint(codes) != fmt.Sprint(want) {
		t.Errorf("statuses %v, want %v", codes, want)
	}

	h.ThrottleEveryN(0, 0)
	for i := 0; i < 2*everyN; i++ {
		if rec := get(t, h, nodesPath+"?limit=1"); rec.Code != http.StatusOK {
			t.Errorf("after disabling, request %d: status %d", i, rec.Code)
		}
	}
}

// A watch on one namespace's Events receives an Event added to that namespace
// and not one added to another.
func TestWatch_ANamespacedWatchSeesOnlyItsNamespace(t *testing.T) {
	const (
		watched = "team-0"
		other   = "team-1"
	)
	s := startSmall(t, 5)
	client, err := kubernetes.NewForConfig(s.Config())
	if err != nil {
		t.Fatal(err)
	}
	w, err := client.CoreV1().Events(watched).Watch(context.Background(), metav1.ListOptions{ResourceVersion: s.ResourceVersion()})
	if err != nil {
		t.Fatal(err)
	}
	defer w.Stop()
	eventually(t, 5*time.Second, func() bool { return s.Counts().Watches == 1 }, "the watch to open")

	// The other namespace's Event is added first: were the filter missing or
	// inverted, it would be the first thing the watch delivers.
	s.AddEvent(corev1.Event{ObjectMeta: metav1.ObjectMeta{Name: "elsewhere", Namespace: other}})
	rv := s.AddEvent(corev1.Event{ObjectMeta: metav1.ObjectMeta{Name: "here", Namespace: watched}})
	ev := receive(t, w, 5*time.Second)
	got, ok := ev.Object.(*corev1.Event)
	if ev.Type != watch.Added || !ok || got.Name != "here" || got.Namespace != watched || got.ResourceVersion != rv {
		t.Fatalf("the watch delivered %s %+v, want the Event added to %s", ev.Type, ev.Object, watched)
	}
}

// A watch on Secrets is served as another kind's is: a 200 with the watch's
// media type, the Secrets a list holds as Added events at the list's
// versions, and the bookmark that ends a watch-list's initial events.
func TestWatch_SecretsStreamTheListThenTheBookmark(t *testing.T) {
	h := NewHandler(Options{Seed: 7, Sizes: extended})
	var listed corev1.SecretList
	if err := json.Unmarshal(get(t, h, redactedKindPath).Body.Bytes(), &listed); err != nil || len(listed.Items) != extended.Secrets {
		t.Fatalf("the list holds %d Secrets, %v; want %d", len(listed.Items), err, extended.Secrets)
	}

	// The timeout ends the stream; the state and the bookmark are written
	// before the handler waits on it.
	rec := get(t, h, redactedKindPath+"?watch=true&sendInitialEvents=true&allowWatchBookmarks=true&resourceVersionMatch=NotOlderThan&timeoutSeconds=1")
	if ct := rec.Header().Get(contentTypeHeader); rec.Code != http.StatusOK || ct != k8sruntime.ContentTypeJSON {
		t.Fatalf("the watch: status %d, Content-Type %q: %.200s; want 200 and %q", rec.Code, ct, rec.Body.String(), k8sruntime.ContentTypeJSON)
	}
	frames := json.NewDecoder(rec.Body)
	next := func(what string) (string, corev1.Secret) {
		t.Helper()
		var frame metav1.WatchEvent
		var object corev1.Secret
		if err := frames.Decode(&frame); err != nil {
			t.Fatalf("%s: %v", what, err)
		}
		if err := json.Unmarshal(frame.Object.Raw, &object); err != nil || object.Kind != "Secret" {
			t.Fatalf("%s carries kind %q, %v: %.200s", what, object.Kind, err, frame.Object.Raw)
		}
		return frame.Type, object
	}
	for i, want := range listed.Items {
		eventType, got := next(fmt.Sprintf("event %d", i))
		if eventType != string(watch.Added) || got.Name != want.Name || got.Namespace != want.Namespace || got.UID != want.UID || got.ResourceVersion != want.ResourceVersion {
			t.Fatalf("event %d is %s %s/%s (%s) at %s, want the list's %s/%s (%s) at %s",
				i, eventType, got.Namespace, got.Name, got.UID, got.ResourceVersion, want.Namespace, want.Name, want.UID, want.ResourceVersion)
		}
	}
	eventType, bookmark := next("the bookmark")
	if eventType != string(watch.Bookmark) || bookmark.Annotations[metav1.InitialEventsAnnotationKey] != initialEventsEndValue || bookmark.ResourceVersion != listed.ResourceVersion {
		t.Errorf("after the initial events: %s %+v, want the bookmark at the list's version %s", eventType, bookmark.ObjectMeta, listed.ResourceVersion)
	}
	if frames.More() {
		t.Error("the stream goes on after the bookmark")
	}
	if c := h.Counts(); c.Watches != 1 || c.WatchLists != 1 {
		t.Errorf("counts = %+v; want one watch and one watch-list", c)
	}
}

// Discovery names every kind the fake serves, under its group, with the read
// verbs and the scope the routes enforce.
func TestDiscovery_NamesEveryServedKind(t *testing.T) {
	s := Start(Options{Seed: 7, Sizes: extended})
	t.Cleanup(s.Close)
	client, err := kubernetes.NewForConfig(s.Config())
	if err != nil {
		t.Fatal(err)
	}
	_, lists, err := client.Discovery().ServerGroupsAndResources()
	if err != nil {
		t.Fatal(err)
	}
	type scoped struct {
		groupVersion string
		namespaced   bool
	}
	got := map[string]scoped{}
	for _, list := range lists {
		for _, res := range list.APIResources {
			got[res.Name] = scoped{list.GroupVersion, res.Namespaced}
			if fmt.Sprint(res.Verbs) != fmt.Sprint(readVerbs) {
				t.Errorf("%s: verbs %v, want %v", res.Name, res.Verbs, readVerbs)
			}
		}
	}
	want := map[string]scoped{
		"nodes":                    {"v1", false},
		"namespaces":               {"v1", false},
		"pods":                     {"v1", true},
		"events":                   {"v1", true},
		"services":                 {"v1", true},
		"resourcequotas":           {"v1", true},
		"secrets":                  {"v1", true},
		"deployments":              {"apps/v1", true},
		"replicasets":              {"apps/v1", true},
		"statefulsets":             {"apps/v1", true},
		"daemonsets":               {"apps/v1", true},
		"jobs":                     {"batch/v1", true},
		"cronjobs":                 {"batch/v1", true},
		"horizontalpodautoscalers": {"autoscaling/v2", true},
		"poddisruptionbudgets":     {"policy/v1", true},
	}
	if len(got) != len(want) {
		t.Errorf("discovery names %d resources, want %d: %v", len(got), len(want), got)
	}
	for name, w := range want {
		if got[name] != w {
			t.Errorf("%s: discovered as %+v, want %+v", name, got[name], w)
		}
	}
}
