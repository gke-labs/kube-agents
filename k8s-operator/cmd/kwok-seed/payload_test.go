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

package main

import (
	"context"
	"encoding/json"
	"path/filepath"
	"reflect"
	"regexp"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

const (
	// profilesDir is tests/scale/kwok/profiles from this package.
	profilesDir = "../../../tests/scale/kwok/profiles"
	// heavyPayloadBytes is the smoke-heavy profile's pod_payload_bytes.
	heavyPayloadBytes = 48 << 10
	// heavyPayloadJSONBytes is what that payload adds to a Pod's JSON: the
	// values, 320 bytes of annotation keys and punctuation, 1,376 of
	// environment names and punctuation (payload.go has the sum).
	heavyPayloadJSONBytes = heavyPayloadBytes + 320 + 1376
	// A heavy Pod as the seeder sends it, in JSON, falls in this range: far
	// over the generator's few KiB and far under etcd's 1.5 MiB.
	heavyPodJSONMin = 48 << 10
	heavyPodJSONMax = 64 << 10
)

func preparedPod(t *testing.T, seed int64, i int) *corev1.Pod {
	t.Helper()
	pod := testGenerator(seed, testProfile).Pod(i)
	testLayout(testProfile).preparePod(pod, i)
	return pod
}

func jsonSize(t *testing.T, v any) int {
	t.Helper()
	raw, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return len(raw)
}

func payloadEnv(pod *corev1.Pod) []corev1.EnvVar {
	var env []corev1.EnvVar
	for _, e := range pod.Spec.Containers[0].Env {
		if strings.HasPrefix(e.Name, "KWOK_SEED_PAYLOAD_") {
			env = append(env, e)
		}
	}
	return env
}

func TestAddPodPayloadSize(t *testing.T) {
	plain := preparedPod(t, 7, 3)
	heavy := plain.DeepCopy()
	addPodPayload(heavy, 7, 3, heavyPayloadBytes)

	if got := len(heavy.Annotations); got != 8 {
		t.Fatalf("%d annotations, want 8", got)
	}
	values := 0
	for key, value := range heavy.Annotations {
		if len(value) != heavyPayloadBytes/2/8 {
			t.Errorf("annotation %s holds %d bytes, want %d", key, len(value), heavyPayloadBytes/2/8)
		}
		values += len(value)
	}
	env := payloadEnv(heavy)
	if len(env) != 32 {
		t.Fatalf("%d payload environment variables, want 32", len(env))
	}
	for _, e := range env {
		if len(e.Value) != heavyPayloadBytes/2/32 {
			t.Errorf("environment variable %s holds %d bytes, want %d", e.Name, len(e.Value), heavyPayloadBytes/2/32)
		}
		values += len(e.Value)
	}
	if values != heavyPayloadBytes {
		t.Errorf("the values hold %d bytes, want the payload's %d", values, heavyPayloadBytes)
	}

	plainJSON, heavyJSON := jsonSize(t, plain), jsonSize(t, heavy)
	if got := heavyJSON - plainJSON; got != heavyPayloadJSONBytes {
		t.Errorf("the payload adds %d bytes of JSON to a Pod, want %d", got, heavyPayloadJSONBytes)
	}
	if heavyJSON < heavyPodJSONMin || heavyJSON > heavyPodJSONMax {
		t.Errorf("a heavy Pod is %d bytes of JSON, want between %d and %d", heavyJSON, heavyPodJSONMin, heavyPodJSONMax)
	}
	t.Logf("Pod JSON: %d bytes plain, %d heavy; 500 heavy Pods are %.1f MiB before the status the cluster adds", plainJSON, heavyJSON, float64(500*heavyJSON)/(1<<20))
}

// The padding only adds: with its entries taken out again, the Pod is the
// prepared one.
func TestAddPodPayloadLeavesTheRestOfThePod(t *testing.T) {
	plain := preparedPod(t, 7, 3)
	heavy := plain.DeepCopy()
	addPodPayload(heavy, 7, 3, heavyPayloadBytes)

	if len(heavy.Spec.Containers) != len(plain.Spec.Containers) {
		t.Fatalf("%d containers, want the generator's %d", len(heavy.Spec.Containers), len(plain.Spec.Containers))
	}
	stripped := heavy.DeepCopy()
	stripped.Annotations = plain.Annotations
	stripped.Spec.Containers[0].Env = stripped.Spec.Containers[0].Env[:len(plain.Spec.Containers[0].Env)]
	if !reflect.DeepEqual(stripped, plain) {
		t.Errorf("the padding changed more than annotations and trailing environment variables:\n%+v\nwant\n%+v", stripped, plain)
	}
}

func TestAddPodPayloadIsReproducibleAndDistinct(t *testing.T) {
	padded := func(seed int64, i int) *corev1.Pod {
		pod := preparedPod(t, seed, i)
		addPodPayload(pod, seed, i, heavyPayloadBytes)
		return pod
	}
	if !reflect.DeepEqual(padded(7, 3), padded(7, 3)) {
		t.Error("one seed and index gave two different Pods")
	}
	const key = "kwok-seed.example.com/payload-00"
	base := padded(7, 3).Annotations[key]
	if base == "" {
		t.Fatalf("no annotation %s", key)
	}
	if base == padded(7, 4).Annotations[key] {
		t.Error("two Pods of one run carry the same value")
	}
	if base == padded(8, 3).Annotations[key] {
		t.Error("two seeds gave the same value")
	}
	if other := padded(7, 3).Annotations["kwok-seed.example.com/payload-01"]; base == other {
		t.Error("two annotations of one Pod carry the same value")
	}
}

func TestAddPodPayloadSmallAndOdd(t *testing.T) {
	// Three bytes: one for the annotations, two for the environment; a
	// share of nothing adds no entry.
	pod := preparedPod(t, 7, 3)
	addPodPayload(pod, 7, 3, 3)
	if len(pod.Annotations) != 1 || len(pod.Annotations["kwok-seed.example.com/payload-00"]) != 1 {
		t.Errorf("annotations = %v, want one of one byte", pod.Annotations)
	}
	env := payloadEnv(pod)
	if len(env) != 2 || len(env[0].Value) != 1 || len(env[1].Value) != 1 {
		t.Errorf("payload environment = %+v, want two of one byte", env)
	}

	// An amount no count divides is still spent to the byte.
	odd := preparedPod(t, 7, 3)
	addPodPayload(odd, 7, 3, 1001)
	total := 0
	for _, value := range odd.Annotations {
		total += len(value)
	}
	for _, e := range payloadEnv(odd) {
		total += len(e.Value)
	}
	if total != 1001 {
		t.Errorf("the values hold %d bytes, want 1001", total)
	}

	// A Pod without a container takes the annotation half only.
	bare := &corev1.Pod{}
	addPodPayload(bare, 7, 3, 1000)
	if len(bare.Annotations) != 8 {
		t.Errorf("%d annotations on a Pod without containers, want 8", len(bare.Annotations))
	}
}

func TestShares(t *testing.T) {
	cases := []struct {
		total, parts int
		want         []int
	}{
		{10, 4, []int{3, 3, 2, 2}},
		{8, 4, []int{2, 2, 2, 2}},
		{2, 4, []int{1, 1, 0, 0}},
		{0, 3, []int{0, 0, 0}},
	}
	for _, c := range cases {
		if got := shares(c.total, c.parts); !reflect.DeepEqual(got, c.want) {
			t.Errorf("shares(%d, %d) = %v, want %v", c.total, c.parts, got, c.want)
		}
	}
}

func TestPayloadText(t *testing.T) {
	alphabet := regexp.MustCompile(`^[A-Za-z0-9+/]*$`)
	for _, n := range []int{0, 1, 42, 43, 44, 768, 3072} {
		text := payloadText(7, 3, "name", n)
		if len(text) != n {
			t.Errorf("payloadText(%d) is %d bytes", n, len(text))
		}
		if !alphabet.MatchString(text) {
			t.Errorf("payloadText(%d) = %q, want unpadded base64 text", n, text)
		}
	}
	// Not one block repeated: the second block of a value differs from the
	// first, or a compressor would fold the value to one block.
	text := payloadText(7, 3, "name", 86)
	if text[:43] == text[43:] {
		t.Errorf("the value repeats its first block: %q", text)
	}
}

// smoke-heavy is the smoke profile's counts with heavier Pods, and the
// profiles without a payload decode to none.
func TestHeavyProfileFileIsTheSmokeCountsWithAPayload(t *testing.T) {
	smoke, err := loadProfile(filepath.Join(profilesDir, "smoke.json"))
	if err != nil {
		t.Fatal(err)
	}
	heavy, err := loadProfile(filepath.Join(profilesDir, "smoke-heavy.json"))
	if err != nil {
		t.Fatal(err)
	}
	large, err := loadProfile(filepath.Join(profilesDir, "large-cluster.json"))
	if err != nil {
		t.Fatal(err)
	}
	if smoke != smokeProfile {
		t.Errorf("smoke.json = %+v, want %+v", smoke, smokeProfile)
	}
	if smoke.PodPayloadBytes != 0 || large.PodPayloadBytes != 0 {
		t.Errorf("payloads: smoke %d, large-cluster %d; want none", smoke.PodPayloadBytes, large.PodPayloadBytes)
	}
	want := smoke
	want.PodPayloadBytes = heavyPayloadBytes
	if heavy != want {
		t.Errorf("smoke-heavy.json = %+v, want %+v", heavy, want)
	}
	if err := heavy.validate(); err != nil {
		t.Errorf("smoke-heavy.json does not validate: %v", err)
	}
}

func TestValidatePodPayload(t *testing.T) {
	p := smokeProfile
	p.PodPayloadBytes = maxPodPayloadBytes
	if err := p.validate(); err != nil {
		t.Errorf("the largest payload: %v", err)
	}
	for _, payload := range []int{-1, maxPodPayloadBytes + 1} {
		p.PodPayloadBytes = payload
		if err := p.validate(); err == nil || !strings.Contains(err.Error(), "pod_payload_bytes must be between 0 and 262144") {
			t.Errorf("payload %d: err = %v, want it refused by name", payload, err)
		}
	}
}

// A profile without a payload is written as it was before the key existed:
// the summary a smoke or large-cluster run writes does not change.
func TestProfileWithoutAPayloadMarshalsAsBefore(t *testing.T) {
	raw, err := json.Marshal(smokeProfile)
	if err != nil {
		t.Fatal(err)
	}
	if string(raw) != smokeJSON {
		t.Errorf("profile JSON = %s, want %s", raw, smokeJSON)
	}
	heavy := smokeProfile
	heavy.PodPayloadBytes = heavyPayloadBytes
	raw, err = json.Marshal(heavy)
	if err != nil {
		t.Fatal(err)
	}
	if want := strings.TrimSuffix(smokeJSON, "}") + `,"pod_payload_bytes":49152}`; string(raw) != want {
		t.Errorf("heavy profile JSON = %s, want %s", raw, want)
	}
}

// seed pads the Pods of a profile with a payload and of no other: a run
// without one creates exactly the Pods preparePod makes.
func TestSeedPadsPodsOnlyForAProfileWithAPayload(t *testing.T) {
	quietLog(t)
	ctx := context.Background()
	f := seedFlags()
	for _, payload := range []int{0, 1024} {
		prof := seedProfile
		prof.PodPayloadBytes = payload
		lay := seedLayout(f, prof)
		client := newClientset()
		s, err := seed(ctx, client, newMetadataClient(t, defaultServiceAccounts(lay)...), f, prof)
		if err != nil {
			t.Fatalf("payload %d: seed: %v", payload, err)
		}
		if s.Profile != prof {
			t.Errorf("payload %d: summary carries profile %+v, want %+v", payload, s.Profile, prof)
		}
		pods, err := client.CoreV1().Pods(metav1.NamespaceAll).List(ctx, metav1.ListOptions{})
		if err != nil {
			t.Fatal(err)
		}
		if len(pods.Items) != prof.Pods {
			t.Fatalf("payload %d: %d pods, want %d", payload, len(pods.Items), prof.Pods)
		}
		gen := testGenerator(f.seed, prof)
		created := map[string]*corev1.Pod{}
		for i := range pods.Items {
			created[pods.Items[i].Namespace+"/"+pods.Items[i].Name] = &pods.Items[i]
		}
		for i := range prof.Pods {
			want := gen.Pod(i)
			lay.preparePod(want, i)
			if payload > 0 {
				addPodPayload(want, f.seed, i, payload)
			}
			got := created[want.Namespace+"/"+want.Name]
			if got == nil {
				t.Fatalf("payload %d: pod %d (%s/%s) was not created", payload, i, want.Namespace, want.Name)
			}
			if !reflect.DeepEqual(got.Annotations, want.Annotations) || !reflect.DeepEqual(got.Spec, want.Spec) {
				t.Errorf("payload %d: pod %d differs from the prepared one in annotations or spec", payload, i)
			}
			if size := len(got.Annotations) + len(payloadEnv(got)); (payload == 0) != (size == 0) {
				t.Errorf("payload %d: pod %d carries %d payload entries", payload, i, size)
			}
		}
	}
}
