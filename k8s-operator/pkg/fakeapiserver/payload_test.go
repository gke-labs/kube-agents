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
