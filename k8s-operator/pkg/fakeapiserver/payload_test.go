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
	"bytes"
	"compress/gzip"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"regexp"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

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

// A payload of zero or less adds nothing and does not panic.
func TestAddPodPayloadOfZeroOrLessLeavesThePod(t *testing.T) {
	plain := NewGenerator(7, Sizes{Nodes: 1, Pods: 1, Events: 1}).Pod(0)
	for _, payload := range []int{0, -1, -1024} {
		pod := plain.DeepCopy()
		AddPodPayload(pod, 7, 0, payload)
		if !reflect.DeepEqual(pod, plain) {
			t.Errorf("a payload of %d changed the Pod", payload)
		}
	}
	sizes := Sizes{Nodes: 1, Pods: 1, Events: 1, PodPayloadBytes: -1}
	if got := NewGenerator(7, sizes).Pod(0); !reflect.DeepEqual(got, plain) {
		t.Error("a generator with a negative payload changed the Pod")
	}
}

// A generator whose sizes carry a payload pads every Pod with the bytes
// AddPodPayload gives the plain Pod, and one whose sizes carry none makes
// the Pods it made before the field existed.
func TestGeneratorPadsPodsWhenItsSizesAskForIt(t *testing.T) {
	sizes := Sizes{Nodes: 3, Pods: 9, Events: 5}
	padded := sizes
	padded.PodPayloadBytes = 1024
	plain, heavy := NewGenerator(7, sizes), NewGenerator(7, padded)
	for i := 0; i < sizes.Pods; i++ {
		want := plain.Pod(i)
		if len(want.Annotations) != 0 {
			t.Fatalf("pod %d of a generator without a payload carries annotations %v", i, want.Annotations)
		}
		AddPodPayload(want, 7, i, 1024)
		if got := heavy.Pod(i); !reflect.DeepEqual(got, want) {
			t.Errorf("pod %d of a generator with a payload is not the plain Pod padded by AddPodPayload", i)
		}
	}
	if got := heavy.Sizes().PodPayloadBytes; got != 1024 {
		t.Errorf("Sizes().PodPayloadBytes = %d, want 1024", got)
	}
}

// A fake cluster serves the padded Pods: a page of them weighs the padding
// more than the plain page, and gzip keeps most of it, which is what makes
// the page heavy on a path that compresses too.
func TestHandlerServesPaddedPodsThatGzipKeepsHeavy(t *testing.T) {
	const (
		pods         = 20
		payloadBytes = 48 << 10
		// What that payload adds to one Pod's JSON (payload.go has the sum).
		payloadJSONBytes = payloadBytes + 320 + 1376
	)
	page := func(sizes Sizes) []byte {
		t.Helper()
		rec := httptest.NewRecorder()
		NewHandler(Options{Seed: 7, Sizes: sizes}).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/v1/pods?limit=500", nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
		}
		return rec.Body.Bytes()
	}
	sizes := Sizes{Nodes: 3, Pods: pods, Events: 5}
	plain := page(sizes)
	sizes.PodPayloadBytes = payloadBytes
	heavy := page(sizes)
	if got := len(heavy) - len(plain); got != pods*payloadJSONBytes {
		t.Errorf("the padding adds %d bytes to a page of %d Pods, want %d", got, pods, pods*payloadJSONBytes)
	}
	var list corev1.PodList
	if err := json.Unmarshal(heavy, &list); err != nil || len(list.Items) != pods {
		t.Fatalf("the padded page decodes to %d Pods, %v; want %d", len(list.Items), err, pods)
	}
	var compressed bytes.Buffer
	zw := gzip.NewWriter(&compressed)
	if _, err := zw.Write(heavy); err != nil {
		t.Fatal(err)
	}
	if err := zw.Close(); err != nil {
		t.Fatal(err)
	}
	// Base64 text of hash output carries six bits a byte, so gzip cannot
	// take the values under three quarters; anything under two thirds of
	// the page would mean the padding repeats.
	if compressed.Len()*3 < len(heavy)*2 {
		t.Errorf("gzip shrinks the padded page from %d to %d bytes, under two thirds: the padding compresses", len(heavy), compressed.Len())
	}
	t.Logf("a page of %d padded Pods: %d bytes of JSON, %d in gzip (%.0f%%)", pods, len(heavy), compressed.Len(), 100*float64(compressed.Len())/float64(len(heavy)))
}

// A Secret's padding is annotation values of the payload's size, the same
// for one seed, and none for a payload of zero or less; its data stays one
// small value whatever the payload.
func TestGeneratorPadsSecretsInTheirAnnotations(t *testing.T) {
	const payloadBytes = 1027
	sizes := Sizes{Nodes: 1, Pods: 1, Events: 1, Secrets: 9, SecretPayloadBytes: payloadBytes}
	heavy := NewGenerator(7, sizes)
	seen := map[string]bool{}
	for i := 0; i < sizes.Secrets; i++ {
		secret := heavy.Secret(i)
		total := 0
		for _, value := range secret.Annotations {
			total += len(value)
			if seen[value] {
				t.Errorf("secret %d repeats a value of another annotation", i)
			}
			seen[value] = true
		}
		if total != payloadBytes || len(secret.Annotations) != secretPayloadAnnotations {
			t.Errorf("secret %d carries %d bytes over %d annotations, want %d over %d", i, total, len(secret.Annotations), payloadBytes, secretPayloadAnnotations)
		}
		if len(secret.Data) != 1 || len(secret.Data[secretDataKey]) > len(secret.Name) {
			t.Errorf("secret %d carries data %v, want the one small value", i, secret.Data)
		}
		if again := NewGenerator(7, sizes).Secret(i); !reflect.DeepEqual(again, secret) {
			t.Errorf("secret %d differs between two generators of one seed", i)
		}
	}
	for _, payload := range []int{0, -1} {
		sizes.SecretPayloadBytes = payload
		if got := NewGenerator(7, sizes).Secret(0).Annotations; got != nil {
			t.Errorf("a payload of %d adds annotations %v", payload, got)
		}
	}
}

// A fake cluster lists its Secrets at the cluster-wide and the namespaced
// path and gets one by name, and answers the Accept header k8s-api-proxy
// sends for a Secret list with the metadata alone, padding included and no
// data: the page the proxy buffers to redact. At the payload and the page
// size of the scale lane's Secret read that page stays under the 16 MiB the
// proxy buffers (maxSecretResponseBytes in k8s-api-proxy's secrets.go), and
// over three quarters of it, so a run loads the buffer near its bound.
func TestHandlerServesPaddedSecretsAsTheMetadataTheProxyBuffers(t *testing.T) {
	const (
		secrets = 600
		// tests/scale/kwok/profiles/fake/smoke-secrets.json and saturation.sh's PAGE_LIMIT.
		payloadBytes     = 28 << 10
		pageLimit        = 500
		proxyBufferBytes = 16 << 20
		proxyAccept      = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"
	)
	h := NewHandler(Options{Seed: 7, Sizes: Sizes{Nodes: 1, Pods: 1, Events: 1, Secrets: secrets, SecretPayloadBytes: payloadBytes}})
	ask := func(path, accept string) []byte {
		t.Helper()
		req := httptest.NewRequest(http.MethodGet, path, nil)
		if accept != "" {
			req.Header.Set(acceptHeader, accept)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("%s: status %d: %.200s", path, rec.Code, rec.Body.String())
		}
		return rec.Body.Bytes()
	}

	page := ask("/api/v1/secrets?limit=500", proxyAccept)
	if len(page) >= proxyBufferBytes || len(page)*4 < proxyBufferBytes*3 {
		t.Errorf("the page the proxy is sent is %d bytes, want under %d and at least three quarters of it", len(page), proxyBufferBytes)
	}
	var partial metav1.PartialObjectMetadataList
	if err := json.Unmarshal(page, &partial); err != nil || partial.Kind != partialMetadataListKind || len(partial.Items) != pageLimit || partial.Continue == "" {
		t.Fatalf("the page decodes to kind %q, %d items, continue %q, %v; want %d items of a list that goes on", partial.Kind, len(partial.Items), partial.Continue, err, pageLimit)
	}
	if bytes.Contains(page, []byte(`"data"`)) {
		t.Error("the metadata page carries a data field")
	}
	padding := 0
	for _, value := range partial.Items[0].Annotations {
		padding += len(value)
	}
	if padding != payloadBytes {
		t.Errorf("the first item carries %d bytes of annotation values, want %d", padding, payloadBytes)
	}
	t.Logf("a page of %d padded Secrets as metadata: %d bytes", pageLimit, len(page))

	var full corev1.SecretList
	if err := json.Unmarshal(ask("/api/v1/secrets?limit=3", ""), &full); err != nil || len(full.Items) != 3 || len(full.Items[0].Data) != 1 {
		t.Fatalf("the full list decodes to %d Secrets, %v; want 3 with their data", len(full.Items), err)
	}
	first := full.Items[0]
	var inNamespace corev1.SecretList
	if err := json.Unmarshal(ask("/api/v1/namespaces/"+first.Namespace+"/secrets", ""), &inNamespace); err != nil || len(inNamespace.Items) == 0 || len(inNamespace.Items) >= secrets {
		t.Fatalf("the namespaced list holds %d Secrets, %v; want some and not all %d", len(inNamespace.Items), err, secrets)
	}
	for _, item := range inNamespace.Items {
		if item.Namespace != first.Namespace {
			t.Errorf("the list of %s holds a Secret of %s", first.Namespace, item.Namespace)
		}
	}
	var one corev1.Secret
	if err := json.Unmarshal(ask("/api/v1/namespaces/"+first.Namespace+"/secrets/"+first.Name, ""), &one); err != nil || one.Name != first.Name || one.UID != first.UID {
		t.Errorf("the get by name returned %s (%s), %v; want %s (%s)", one.Name, one.UID, err, first.Name, first.UID)
	}
}
