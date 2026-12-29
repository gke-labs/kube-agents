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
	"errors"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// runningRig is the meta rig with every bus pod Running at an IP, and a
// /varz that answers from the versions map (pod name to version). A pod
// left out of the map answers as itself with no version.
func runningRig(t *testing.T, versions map[string]string, edit func([]client.Object) []client.Object) (*metaRig, *[]string) {
	t.Helper()
	m := newMetaRig(t, func(m *metaRig, objs []client.Object) []client.Object {
		for _, o := range objs {
			if pod, ok := o.(*corev1.Pod); ok {
				pod.Status.Phase = corev1.PodRunning
				pod.Status.PodIP = "10.0.0.1"
			}
		}
		if edit != nil {
			objs = edit(objs)
		}
		return objs
	})
	var asked []string
	m.r.busVarz = func(_ context.Context, _ *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		asked = append(asked, pod.Name)
		return a2aBusVarz{Name: pod.Name, Version: versions[pod.Name]}, nil
	}
	return m, &asked
}

func (m *metaRig) runningVersions() []a2aBusRunningVersion {
	m.t.Helper()
	got, err := m.r.readA2ABusRunningVersions(context.Background(), m.agent, m.sts)
	if err != nil {
		m.t.Fatal(err)
	}
	return got
}

// Each server's version is its own /varz answer, one per ordinal, in order.
// A bus mid-roll reports two versions at once, and the read keeps both.
func TestEachBusServerReportsItsRunningVersion(t *testing.T) {
	m, _ := runningRig(t, map[string]string{metaN0: "2.12.15", metaN1: "2.11.17", metaN2: "2.12.15"}, nil)
	got := m.runningVersions()
	var pods, versions []string
	for _, v := range got {
		if v.Err != nil || v.Down {
			t.Fatalf("%s: err %v, down %v", v.Pod, v.Err, v.Down)
		}
		pods, versions = append(pods, v.Pod), append(versions, v.Version.String())
	}
	if !slices.Equal(pods, []string{metaN0, metaN1, metaN2}) || !slices.Equal(versions, []string{"2.12.15", "2.11.17", "2.12.15"}) {
		t.Errorf("read %v at %v", pods, versions)
	}
	if got[1].Reported != "2.11.17" {
		t.Errorf("reported %q, want the server's own string", got[1].Reported)
	}
}

// An ordinal with no running pod is Down and is never asked: there's no
// version to guess for it.
func TestARunningVersionReadMarksAServerNotRunningDown(t *testing.T) {
	m, asked := runningRig(t, map[string]string{metaN0: "2.11.17", metaN1: "2.11.17"}, func(objs []client.Object) []client.Object {
		var kept []client.Object
		for _, o := range objs {
			if pod, ok := o.(*corev1.Pod); ok {
				if pod.Name == metaN2 {
					continue // no pod
				}
				if pod.Name == metaN1 {
					pod.Status.Phase = corev1.PodPending
				}
			}
			kept = append(kept, o)
		}
		return kept
	})
	got := m.runningVersions()
	if len(got) != 3 || got[0].Down || !got[1].Down || !got[2].Down {
		t.Fatalf("read %+v; want %s up, %s and %s down", got, metaN0, metaN1, metaN2)
	}
	if got[1].Version != (a2aBusServerVersion{}) || got[1].Err != nil {
		t.Errorf("a down server carries %+v", got[1])
	}
	if !slices.Equal(*asked, []string{metaN0}) {
		t.Errorf("asked %v, want only the running server", *asked)
	}
}

// Only this StatefulSet's ordinal pods are asked: a pod that copies its
// labels and owner reference under another name adds no version.
func TestTheRunningVersionReadAsksOnlyTheStatefulSetsPods(t *testing.T) {
	m, asked := runningRig(t, map[string]string{metaN0: "2.11.17", metaN1: "2.11.17", metaN2: "2.11.17"}, func(objs []client.Object) []client.Object {
		decoy := objs[len(objs)-1].DeepCopyObject().(*corev1.Pod)
		decoy.Name, decoy.UID = "test-agent-a2a-nats-decoy", "decoy-uid"
		return append(objs, decoy)
	})
	got := m.runningVersions()
	if len(got) != 3 || !slices.Equal(*asked, []string{metaN0, metaN1, metaN2}) {
		t.Errorf("asked %v, read %d", *asked, len(got))
	}
}

// A pod at an ordinal's name that this StatefulSet doesn't control, with no
// owner or another one, is no server of this bus: its ordinal is Down and it
// is never asked.
func TestTheRunningVersionReadSkipsAPodThisStatefulSetDoesNotControl(t *testing.T) {
	for name, owners := range map[string][]metav1.OwnerReference{
		"no owner":      nil,
		"another owner": {{APIVersion: "apps/v1", Kind: "StatefulSet", Name: "test-agent-a2a-nats", UID: "other-uid", Controller: ptr.To(true)}},
	} {
		t.Run(name, func(t *testing.T) {
			m, asked := runningRig(t, map[string]string{metaN0: "2.11.17", metaN1: "2.11.17", metaN2: "9.9.9"}, func(objs []client.Object) []client.Object {
				for _, o := range objs {
					if pod, ok := o.(*corev1.Pod); ok && pod.Name == metaN2 {
						pod.OwnerReferences = owners
					}
				}
				return objs
			})
			got := m.runningVersions()
			if len(got) != 3 || !got[2].Down || got[2].Version != (a2aBusServerVersion{}) {
				t.Errorf("%s read as %+v; want Down with no version", metaN2, got[2])
			}
			if slices.Contains(*asked, metaN2) {
				t.Errorf("asked %v; the uncontrolled pod must not be", *asked)
			}
		})
	}
}

// An answer under another server's name is no answer: an address reused by
// another pod mustn't speak for this one.
func TestARunningVersionAnswerFromAnotherServerIsNoAnswer(t *testing.T) {
	m, _ := runningRig(t, nil, nil)
	m.r.busVarz = func(_ context.Context, _ *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		if pod.Name == metaN1 {
			return a2aBusVarz{Name: metaN0, Version: "2.14.10"}, nil
		}
		return a2aBusVarz{Name: pod.Name, Version: "2.11.17"}, nil
	}
	got := m.runningVersions()
	if got[1].Err == nil || got[1].Version != (a2aBusServerVersion{}) || got[1].Reported != "" {
		t.Errorf("%s answered as %s: %+v; want an error and no version", metaN1, metaN0, got[1])
	}
	if got[0].Err != nil || got[2].Err != nil {
		t.Errorf("the other servers: %v, %v", got[0].Err, got[2].Err)
	}
}

// A failed read is carried, not papered over.
func TestAFailedRunningVersionReadIsAnError(t *testing.T) {
	m, _ := runningRig(t, nil, nil)
	boom := errors.New("connection refused")
	m.r.busVarz = func(context.Context, *agentv1alpha1.PlatformAgent, *corev1.Pod) (a2aBusVarz, error) {
		return a2aBusVarz{}, boom
	}
	for _, v := range m.runningVersions() {
		if !errors.Is(v.Err, boom) || v.Down {
			t.Errorf("%s: %+v", v.Pod, v)
		}
	}
}

// Only a full release version counts. A line, a pre-release or a build
// suffix names no release a hop can be checked against.
func TestARunningVersionMustBeAFullRelease(t *testing.T) {
	for reported, want := range map[string]string{
		"2.14.10":     "2.14.10",
		"2.11.17":     "2.11.17",
		"":            "",
		"2.12":        "",
		"latest":      "",
		"2.12.0-RC.1": "",
		"2.12.0+abc":  "",
		"2.x.1":       "",
		"v2.12.0":     "",
		"2.012.0":     "",
		" 2.12.0":     "",
	} {
		t.Run(reported, func(t *testing.T) {
			m, _ := runningRig(t, map[string]string{metaN0: reported}, nil)
			got := m.runningVersions()[0]
			if want == "" {
				if got.Err == nil || got.Version != (a2aBusServerVersion{}) {
					t.Errorf("%q read as %+v; want an error and no version", reported, got)
				}
				if got.Reported != reported {
					t.Errorf("reported %q, want %q kept for the message", got.Reported, reported)
				}
				return
			}
			if got.Err != nil || got.Version.String() != want {
				t.Errorf("%q read as %+v, err %v; want %s", reported, got.Version, got.Err, want)
			}
		})
	}
}

// The HTTP read follows no redirect, takes only a 200, caps the body, and
// decodes the version.
func TestTheVarzReadAt(t *testing.T) {
	elsewhere := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"server_name":"` + metaN0 + `","version":"9.9.9"}`))
	}))
	defer elsewhere.Close()
	cases := map[string]struct {
		handler     http.HandlerFunc
		wantVersion string
	}{
		"decodes": {handler: func(w http.ResponseWriter, _ *http.Request) {
			_, _ = w.Write([]byte(`{"server_name":"` + metaN0 + `","version":"2.11.17","start":"s","config_load_time":"l"}`))
		}, wantVersion: "2.11.17"},
		"redirect": {handler: func(w http.ResponseWriter, r *http.Request) {
			http.Redirect(w, r, elsewhere.URL+"/varz", http.StatusFound)
		}},
		"not 200": {handler: func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"server_name":"` + metaN0 + `","version":"2.11.17"}`))
		}},
		"over the cap": {handler: func(w http.ResponseWriter, _ *http.Request) {
			_, _ = w.Write([]byte(`{"server_name":"` + metaN0 + `","version":"2.11.17","pad":"` + strings.Repeat("x", a2aBusVarzMaxBytes) + `"}`))
		}},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewServer(c.handler)
			defer srv.Close()
			got, err := a2aBusReadVarzAt(context.Background(), srv.URL+a2aBusVarzPath, metaN0)
			if c.wantVersion == "" {
				if err == nil {
					t.Errorf("read %+v; want an error", got)
				}
				return
			}
			if err != nil || got.Version != c.wantVersion || got.Name != metaN0 {
				t.Errorf("read %+v, err %v", got, err)
			}
		})
	}
}
